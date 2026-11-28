# Sentinel AI functions: investigation and fixes (2026-11-19)

Owner report in chat: "DPIA and Ropa AI functions are not working. Investigate all AI functions". Decisions below are chat confirmation, not sign-off.

## How it was tested

- The real app ran locally on a throwaway SQLite file with a stand-in AI provider (OpenAI protocol, `AI_PROVIDER=ollama` pointed at a local stub). The harness lives in the session scratchpad and is not committed.
- A DPO persona clicked the real DPIA buttons, and every Sentinel AI endpoint was called with the exact bodies the page sends.
- Three conditions:
  - a working provider;
  - a policy that blocks personal data;
  - a provider that spends its whole answer budget thinking (`finish_reason=length`, as a reasoning model does).
- A sweep compared the keys every page sends to an AI endpoint with the keys the route reads, across all modules.

## Findings

| # | Finding | Outcome |
| --- | --- | --- |
| A1 | With a working provider, every Sentinel AI endpoint answered, and the DPIA research report opened from the real button. The live failure therefore comes from the server's provider or AI policy, which A2 hid. | Server check below. |
| A2 | Sentinel's AI helper turned every failure into a 500 "AI processing failed", including the organization's AI policy refusing the call. The page then showed only "Generation failed" or "AI scoring failed". A policy that blocks personal data (every Sentinel feature sends `business` and `personal`) looked the same as a provider outage. Sentinel was the only module that did this; the others use `must_answer` and the app-wide handlers. | Fixed. |
| A3 | DPIA "Suggest risks" sent `activity`/`categories`; the route reads `activity_type`/`data_categories`. Every request was a 400 "activity_type is required". | Fixed. |
| A4 | RoPA "AI score" read `risk_level`/`ai_risk_notes` from the answer, but the route returns `risk_score`/`rationale`. The toast said "Risk scored: updated". "Score all" swallowed every failure and still said "AI scoring complete". | Fixed. |
| A5 | `sentinel_index.js` loaded without a version tag. Production serves `/static/` as immutable for 7 days, so browsers would keep the old script for up to a week after a release. Confirmed locally: the page ran the cached copy until the tag changed. | `?v=2` added. |
| A6 | Sentinel chat passed browser-sent history roles straight to the provider, so a client could add a `system` message. Malformed history items caused a 500. | Fixed: only user and assistant turns, user turns wrapped, 4000 characters each. |
| A7 | Two error messages were written with `innerHTML` from the server's text (privacy notice and policy draft dialogs). | Changed to `textContent`. |
| A8 | Small answer limits on a reasoning model: legal basis 300 tokens, RoPA score 500, risks 800, and the control auto-mapper 120. If the production model reasons first, these can run out before any answer. The auto-mapper then silently records "none". | Not changed until the server log confirms it (see D2). |

## Decisions

- **D1 Sentinel uses the shared failure path.**
  - What changed: `call_ai` and `ai_chat` now run inside `must_answer()`. A policy refusal is a 403 with its own sentence. A missing key or provider failure is a 503 "could not produce an answer just now", with the provider's error and stack logged as "AI call failed". An answer that cannot be read is a 503 with the unreadable sentence.
  - Why: the person needs to know whether to ask an administrator (policy) or try again (provider).
  - Cost: the provider's raw error text is no longer in the HTTP response, only in the log.
  - Change: `_ai_unreadable` in `modules/sentinel/routes.py`, and `call_ai` in `modules/sentinel/ai_service.py`.
- **D2 Answer limits stay until there is evidence.**
  - Why: raising limits without knowing the cause would change cost reservations for no proven gain.
  - Cost: if the log shows "exhausted its completion budget", a follow-up raises those limits.
  - Change: the `max_tokens` values in `modules/sentinel/ai_service.py` and `core/auto_mapper.py`.

## Checks

- New `tests/test_sentinel_ai_errors.py`: policy refusal (403 with its sentence), provider failure (503, nothing saved, provider words kept out of the response), unreadable answer (503), risk suggestion fields (route and page), and chat history filtering.
- 223 passed: the new tests plus `test_sentinel_write_scope`, `test_ai_call_guard`, `test_ai_declarations`, `test_ai_policy` and `test_sentinel_dpia_form`.
- `node --check` passes.
- Browser, locally: the real research button showed "Research failed: Your organization's AI policy does not allow this kind of data to be sent."

## Change log

- 2026-11-19, server journal (owner ran it): all 7 Sentinel AI failures today (10:28 to 10:37 CAT) were the organization's AI policy refusing personal data ("Your organization's AI policy does not allow this kind of data to be sent."). Root cause of A1 confirmed: the production AI policy does not allow the `personal` data category, and every Sentinel AI feature sends `business` and `personal`. No provider or answer-length failures, so D2 stands (no limit change). Remedy is an owner decision on the admin AI policy page, not code.
- 2026-11-19: branch `claude/sentinel-ai-errors` from master 7b21a437. Changed `ai_service.py`, `routes.py`, `sentinel_index.js` and the `index.html` script tag. New test file. Not committed or pushed.
