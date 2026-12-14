# PitchLine test results

**Run date:** 2026-12-14  
**Server:** `uv run uvicorn main:app --host 127.0.0.1 --port 8000 --reload`  
**Status:** Running at http://localhost:8000

## Results

- **Live AI pitch:** Passed through `/ws/sim/{pin}`. Cerebras streamed a shark reply; the parallel evaluator returned a validated `EvalResult`.
- **Room and HTTP routes:** Passed page load, 4-digit room creation, leaderboard response, missing-verdict 404, and shareable-verdict page.
- **Dashboard and simulator:** Passed initial state delivery, simulator turn handling, interrupt event, and separate room state.
- **Twilio relay:** Passed local four-digit DTMF PIN pairing.
- **Funded flow:** Deterministic WebSocket test passed Victor-to-Elena takeover, one-time takeover alert, flag recording, Elena offer acceptance, final spoken line, funded Term Sheet, verdict lookup, and leaderboard inclusion.
- **Persistence fallback:** Passed using in-memory storage because Supabase is not configured in this environment.
- **Static/code checks:** Python compilation and embedded frontend JavaScript syntax check passed.
- **Streaming resilience:** Passed forced-empty and forced-error tests for both Cerebras models, Gemini fallback, guaranteed final spoken line, and provider/model TTFT logging. A live Gemini stream successfully served a reply after both Cerebras streams were forced empty.
- **Automated regression tests:** `uv run python -m unittest discover -s tests -v` passed all 3 streaming fallback tests.
- **Supabase schema:** `supabase_schema.sql` columns match the fields written and read by the application.

## Notes

An earlier interrupted live simulator pitch received empty text from both Cerebras attempts; this change adds Gemini streaming and a final spoken fallback for that case.

Supabase writes could not be verified against a live project because its URL and key are not configured here. Browser rendering, microphone permissions, and actual Twilio connectivity were not automated; only the local UI assets and WebSocket DTMF pairing were checked.
