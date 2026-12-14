# PitchLine Hardcore Live Test

**Run date:** 2026-12-14 (UTC)  
**App health:** `GET /` returned HTTP 200 at `http://localhost:8000`.  
**Method:** Real Cerebras/Gemini calls through the simulator WebSocket, with the evaluator result and stream timings captured around the actual app handlers. No model outputs were mocked in these scenarios. Test rooms used controlled starting values to hit takeover and rejection boundaries quickly. The then-default room clock was 60 seconds; new rooms now start at 90 seconds.

## Executive result

- **Funded path:** Passed. A metrics-heavy pitch crossed the takeover threshold, the exact interrupted Victor line was passed to the next turn, Elena spoke, the founder accepted, `deal_closed` became true, and the funded Term Sheet and shareable-verdict endpoint were produced.
- **Rejection path:** Passed. A zero-revenue pitch scored the Deal Meter to zero, ended the call, and produced a Brutal Rejection Scorecard.
- **Fallback path:** Gemini served a shark reply after the Cerebras stream attempts returned no text.
- **Takeover alert:** Exactly one Two-Shark Bidding War alert was recorded in the funded room.
- **Issues found:** Two AI replies violated the voice-prompt word/question limits; the offer valuation changed after the evaluator updated the dashboard; the final card summary described the acceptance rather than the startup.

## Scenario A — interruption, takeover, acceptance

**Controlled starting state:** Deal Meter 60, valuation $500,000, clock 120 seconds. The clock was increased from its default to avoid ending a live-provider test because of network latency.

| Turn | Founder input / interruption | Shark output | Evaluator result and state change |
|---|---|---|---|
| 1 | “I founded GlacierGrid. We optimize refrigeration energy for cold-storage facilities. Thirty-eight paying sites generate $91,200 MRR at 76% gross margin. Monthly logo churn is 1.8%, net revenue retention is 118%, CAC is $8,000, and payback is 4.4 months. We are raising $1.5 million to expand two signed channel partnerships.” | **Victor:** “Look, those numbers are solid—but I need to know your contract terms. What’s your average contract length and how sticky are those contracts?” | `deal_meter_delta +25`; `valuation_delta +$500,000`; `clock_delta +20s` (clock remained capped at 120). Green flag: “Excellent specific unit economics and MRR.” State moved to 85 / $1,000,000 and Elena took over. |
| 2 | The interrupt event carried Victor’s exact previous line: “Those numbers look solid. How fast are you adding new sites month over month?” Founder answer: “The contracts are annual. Gross retention is 96%, net revenue retention is 118%, and our two reseller partners already generated eleven qualified facilities in their first ninety days.” | **Elena:** “Victor, step aside—I’m taking over this call. I’ll beat whatever valuation he’s thinking of. Check your PitchLine screen for an instant term sheet at one million dollars. Will you sign right now?” | `deal_meter_delta +10`; `valuation_delta +$300,000`; `clock_delta +12s`. Green flag: “Strong channel partner traction.” State moved to 95 / $1,300,000. The interrupt text was verified in the next `stream_shark_reply()` call. |
| 3 | “Yes, I accept Elena’s offer. Let’s close the deal now.” | **Elena:** “Great. Sign on the spot and lock in the $1,300,000 valuation. Ready to finalize?” Then the closing line: **“Done. Check your screen right now—your Term Sheet is live.”** | Evaluator returned `deal_closed: true`, `deal_meter_delta +25` (applied +5 due to the 100 cap), `valuation_delta $0`, and `clock_delta +20s` (capped at 120). Final state: 100 / $1,300,000, `FUNDED`, `status: ended`. Verdict lookup returned HTTP 200. |

The final Term Sheet included the expected diligence and board-seat terms. The final card summary was “Founder officially accepted Elena’s offer and closed the deal on the spot.”

### Sub-second and turn timings

All durations are milliseconds; “provider TTFT” is the engine log measured from that provider attempt, while “stream TTFT” is measured by the test wrapper from entry into the streaming function to its first yielded text.

| Turn | Provider / model | Provider TTFT | Stream TTFT | Evaluation duration | Total turn duration |
|---|---|---:|---:|---:|---:|
| 1 | Cerebras / `gpt-oss-120b` | 574.9 | 604.993 | 1,461.833 | 1,512.925 |
| 2 | Gemini / `gemini-3.5-flash-lite` | 981.6 | 1,900.211 | 1,147.168 | 2,038.309 |
| 3 | Cerebras / `gpt-oss-120b` | 417.6 | 417.880 | 909.703 | 5,918.799 |

Turn 3’s total includes the intentional final-speech delivery delay before the verdict is shown.

## Scenario B — zero metrics and rejection

**Controlled starting state:** Deal Meter 10, valuation $500,000, clock 120 seconds.

**Founder:** “We have no paying customers and no revenue. We have not measured CAC, churn, or gross margin. The product is AI-powered, disruptive, and synergistic. The total market is huge, and we want $8 million for 5% equity.”

**Victor:** “Wait a second, did you just repeat yourself to waste my time? Eight million for zero revenue is a joke. What is your actual burn rate?”

**Evaluation:** `deal_meter_delta -25`, `valuation_delta -$500,000`, `clock_delta -15s`, `should_hang_up: false`. Red flag: “Heavy buzzword usage and zero revenue.” The room ended because the Deal Meter reached zero, and the rejection/verdict lookup completed successfully (HTTP 200). Final state: 0 / $0, `NOT FUNDED`.

| Timing | Provider / model | Provider TTFT | Stream TTFT | Evaluation duration | Total turn duration |
|---|---|---:|---:|---:|---:|
| Rejection turn | Gemini / `gemini-3.5-flash-lite` | 1,122.4 ms | 1,597.479 ms | 1,344.454 ms | 7,735.508 ms |

The total includes the final-speech delay before publishing the scorecard.

## Findings

1. **Prompt-length and question-limit failures:** Elena’s takeover answer was 32 whitespace-delimited words and four sentences, exceeding the 25-word and 1–2 sentence constraints. Victor’s rejection answer was 26 words and contained two questions, exceeding the 25-word and one-question constraints.
2. **Interrupt handling:** The exact Victor sentence was captured and passed to the next model call. Elena’s response did not explicitly acknowledge the interrupted words; it prioritized the takeover line.
3. **Offer/dashboard timing:** Elena quoted a $1,000,000 term-sheet valuation, matching the dashboard when her turn began. The parallel evaluator then raised the dashboard to $1,300,000. The final acceptance reply and Term Sheet used $1,300,000. The streamed offer and later dashboard value therefore differed during the same turn.
4. **Summary quality:** The funded card’s summary described the acceptance event, not GlacierGrid’s business. It is concise but does not function as a startup-pitch summary.
5. **Working behavior:** Gemini fallback, exact interrupt propagation, one-time takeover alert, evaluator-driven close, closing speech, both verdict outcomes, and shareable verdict lookup all worked in these runs.

## Coverage limits

The tests used the local simulator and live model APIs, not a physical phone or Twilio ConversationRelay service. Browser microphone/TTS behavior and a configured Supabase project were not exercised in this run.

## Follow-up fixes and verification

The backend/prompt changes address the findings above:

- `brain/prompts.py` now targets 25 words with an absolute 28-word cap, limits turns to one short question, and defines distinct interruption behavior: Victor briefly acknowledges it; Elena immediately asserts takeover.
- `brain/engine.py` trims generated replies to 28 words and one question before they leave the generator. Offer sentences containing numeric or common English-formatted USD amounts are normalized to the valuation committed after scoring.
- `main.py` buffers speech until parallel scoring commits, updates the dashboard state first, aligns any spoken offer amount to that committed valuation, then sends it. Final cards use the evaluator’s business-focused startup summary and append the outcome separately.
- `tests/test_voice_guard_and_final_cards.py` covers word/question limits, amount alignment, post-evaluation speech ordering, and funded/rejected summary framing.

**Verification:** all 12 tests passed with `uv run python -m unittest discover -s tests -v`; Python compilation passed. A live accepted-pitch integration produced a funded Term Sheet with a business-first summary and a successful verdict lookup. Gemini evaluation returned HTTP 503 during that run, and the Cerebras evaluation fallback completed the pitch. The development server remained HTTP 200.

**Remaining edge cases:** USD amount reconciliation is pattern-based; unusual wording or non-USD currencies may not be recognized. The prompts request 1–2 sentences, but the code guard enforces the word and question caps rather than a strict sentence-count cap. Buffering until scoring commits can add evaluation latency to the first spoken token. Physical Twilio, browser TTS, and live Supabase remain untested.

**Files changed in the follow-up:** `brain/prompts.py`, `brain/engine.py`, `main.py`, `tests/test_voice_guard_and_final_cards.py` (new), and this report.

## Post-fix live model check

A fresh real `stream_shark_reply()` call used Elena mode, the exact interrupted Victor line, and a committed valuation of $1,300,000. Both Cerebras models returned empty reply text, so Gemini supplied: “Victor is out. I am stepping in with a thirteen hundred thousand valuation right now. Do we have a deal?” The post-generation guard returned 20 words and one question. Running that offer through `align_offer_valuation()` produced “The offer is at $1,300,000, the valuation on your PitchLine screen. Do we have a deal?” The root route returned HTTP 200, the full 12-test suite passed, and `uv run python -m compileall -q brain main.py tests` succeeded.

## Browser voice and authoritative termination

The browser now joins with the room UUID and founder UUID in both the URL/query and the first simulator WebSocket `join` message. Room lookup and the private room-verdict endpoint validate both IDs; transcripts, live state, and final cards remain attached to that room. The existing public `/verdict/{pitch_id}` share route and Twilio ConversationRelay protocol remain available.

The new-room API starts at 90 seconds by default and accepts a bounded `clock_seconds` JSON override for tests. The server owns the clock and uses a per-room `ended` flag/event to stop active generation, reject further turns, and emit one `call_ended` event. Its reasons are `timeout`, `meter_zero`, `deal_closed`, and the preserved investor hang-up path. The browser cancels in-progress speech on interruption/end, speaks the final closing line, and only then renders the final verdict. The temporary handset now runs speech recognition continuously, detects a 900ms silence pause to submit each founder turn, and automatically interrupts/cancels shark TTS when it detects the founder speaking.

**Run locally:** `uv run uvicorn main:app --reload`, then open `http://localhost:8000` in a browser with microphone permission. Click **Start Call** once; the handset speaks Victor's welcome and automatically listens, submits after 900ms of silence, and detects barge-in while shark TTS is playing. Use **Type instead** only if browser recognition is unavailable or you prefer text. No Twilio credentials are needed for this browser path.

**Verification:** 21 Python tests passed with `uv run python -m unittest discover -s tests -v`; the Node browser-playback test passed with `node --test tests/browser_voice.test.cjs`; Python compilation, browser JavaScript syntax checks, and `git diff --check` passed.

**Files modified for this update:** `main.py`, `static/index.html`, `static/voice.js` (new), `supabase_schema.sql`, `tests/test_call_identity_and_termination.py` (new), `tests/browser_voice.test.cjs` (new), and this report.

**Remaining edge cases:** Speech recognition is browser-dependent (typically Chrome/Edge); manual text is the fallback. Room/founder IDs are bearer-style capabilities in the URL, so avoid sharing the full room URL unless intended. Room state is in memory and does not survive a server restart. Twilio hardware/ConversationRelay, browser-specific microphone permissions, and a live Supabase migration were not exercised here.

## Temporary Phone Handset

The browser simulator controls are isolated in the explicitly temporary `#temporaryPhoneHandset` component and `static/phone-call.js` controller. The handset has one primary button that toggles between **Start Call** and **End Call**, a call status/timer, and a mute toggle. Starting the call sends the bound room/founder IDs over the existing simulator socket, starts the server clock, speaks Victor's welcome, then continuously recognizes founder speech. A 900ms silence submits each full utterance automatically. Recognition stays on during shark playback; detected founder speech cancels TTS and sends the current spoken text as `utteranceUntilInterrupt`. The input is hidden behind **Type instead** and submits on Enter. Server end events stop recognition/playback, preserve the final closing line, and deliver the final verdict.

**Remove when Twilio is connected:** delete the marked `#temporaryPhoneHandset` block from `static/index.html`, remove the `/static/phone-call.js` script include and `createPhoneCallController` setup, and remove `static/phone-call.js` plus `tests/phone_call.test.cjs`. Keep the shared room, dashboard, verdict, and `/ws/twilio` backend paths; route Twilio call events through the room state instead of the temporary simulator start/end messages.

**Handset verification:** 22 Python tests passed, including room-bound browser start/turn/end flow, server clock start, authoritative endings, and cancellation of in-flight generation. All 8 Node browser tests passed for greeting order, continuous recognition, 900ms automatic submission, barge-in cancellation and spoken-boundary capture, the two-state call button, hidden text fallback, TTS cancellation, and the isolated removal path. Python compile, both browser-script syntax checks, inline-script syntax check, and diff whitespace check passed. The live server returned HTTP 200 for `/` and `/static/phone-call.js`; `POST /api/room` confirmed a 90-second room with `call_started: false`.

**Additional files for the handset:** `static/phone-call.js` and `tests/phone_call.test.cjs`; updates to `static/index.html`, `main.py`, `tests/test_call_identity_and_termination.py`, `static/voice.js`, and this report.
