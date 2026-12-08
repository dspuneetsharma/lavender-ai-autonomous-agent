# Decisions Log

Engineering notes, one entry per build step: the key decision, why, the rejected alternative, and a common design question with its answer.

## Tech stack in one line each

| Tool | What it is | Why here |
|---|---|---|
| **FastAPI** | Python web framework for building APIs | Validates requests via type hints and gives free Swagger docs at `/docs` |
| **Uvicorn** | The server that runs a FastAPI app | Standard, lightweight ASGI server for local runs |
| **Pydantic** | Data validation using Python classes | Every LLM JSON output and API body is checked against a typed model |
| **pydantic-settings** | Pydantic for config | Reads `.env` into one typed, validated `Settings` object |
| **Groq** (`openai/gpt-oss-120b`) | Hosted LLM API with a free tier | Strong open model, fast inference, no cost |
| **python-docx** | Library to create Word files in Python | The `.docx` is built locally; the LLM only returns text |
| **pytest** | Python test runner | Simple tests, with a fake LLM so no API calls are needed |

---

## Step 1: Setup

- **Decision:** All budgets, limits, paths and the API key live in one typed `Settings` class loaded from `.env`. It checks itself at startup (e.g. per-call cap must not exceed the per-minute window).
- **Why:** No magic numbers in code; tuning is a config change. Bad configs fail at startup, not halfway through a request.
- **Rejected:** Constants scattered in modules, or raw `os.getenv` calls (untyped, unchecked, easy to typo).
- **Also:** Exact pinned versions in `requirements.txt` so a reviewer installs the same environment; `.env` is git-ignored and `.env.example` documents every key.

> **Q: Why is the API key optional in `Settings`?**
> A: Tests run with a fake LLM and must not need a real key. The Groq client checks for the key itself and fails with a clear message if it is missing.

### Layout adjustment (approved after Step 1)

Same functionality and scope as the plan; only the file split changes.

```
app/
  main.py          API routes
  config.py        settings and logging
  schemas.py       Pydantic models
  llm.py           Groq wrapper, token pacer, FakeLLM
  guardrails.py    input checks, plan validation
  grounding.py     record-vs-proposal grounding, completeness gate
  tools.py         tool registry
  agent/
    planner.py     analyze + plan (with one re-plan)
    executor.py    run tasks in dependency order
    review.py      chunked review, repair, verify
    pipeline.py    orchestrates the steps and applies the success/partial/failed rules
  docx_builder.py  render + reopen-verify
```

- **Decision:** Split `agent.py` into an `agent/` package, and move grounding and completeness out of `guardrails.py` into `grounding.py`.
- **Why:** Each file has one job and stays small. Input and plan checks run *before* the LLM writes anything; grounding runs *after* on what it wrote. They are different stages with different tests.
- **Rejected:** One large `agent.py` (hard to read and review) and one `guardrails.py` mixing pre- and post-generation checks.

> **Q: Where does the success/partial/failed decision live?**
> A: Only in `agent/pipeline.py`. The other modules report facts (task failed, item removed, issue unresolved), and the pipeline applies the rules in one place.

---

## Step 2: LLM wrapper (`app/llm.py`)

- **Decision:** One `LLMClient.chat_json()` entry point, sitting on a swappable **transport** (`GroqTransport` for real calls, `FakeLLM` for tests). The client owns every safety rule: per-call cap check, token ceiling, deadline, pacer wait, 429 handling, schema retries and the call ledger.
- **Why:** Tests swap only the network part, so they exercise the *real* pacing and retry code. No rule is duplicated in the agent.
- **Rejected:** Mocking the Groq SDK directly (tests would skip our own logic) and the SDK's built-in retries (set `max_retries=0`). Built-in retries would ignore our budget and deadline.

How it behaves:
- **Errors** fall into three types the agent acts on: `BudgetExhausted` (call not made → task skipped), `ContextTooLarge` (never resent) and `LLMCallFailed` (retries used up).
- **Pacer** is a process-wide sliding 60 s window, capped at 7.5K tokens. Calls book their slot *before* waiting, so two parallel requests can't overbook. After each call, the booking is corrected to the real `usage`.
- **Unknown usage** (timeout, 5xx) keeps the full reservation charged. Being conservative here means we never undercount.
- **Schema** is attached to the system prompt by the client, so it is always included in the token estimate.
- **Retries:** invalid JSON or truncated output gets one feedback message ("your reply was rejected: …") and counts as an attempt, up to 2 retries. A 429 waits for `retry-after` but does not use up an attempt (max 3 waits).
- **Two small config additions:**
  - `GROQ_REASONING_EFFORT=low`: gpt-oss reasoning tokens count toward the 2K completion cap, and "low" keeps truncation rare.
  - `LLM_RATE_LIMIT_FALLBACK_WAIT_S`: used only if a 429 has no `retry-after` header.

> **Q: Why reserve tokens before the call instead of counting after?**
> A: The 8K/min limit is enforced by Groq on what we *send*. If we only counted afterwards, a burst of calls could hit 429s first. Reserving the estimate plus the completion cap up front, then correcting to real usage, keeps us under the limit with no wasted calls.

---

## Step 3: Schemas (`app/schemas.py`)

- **Decision:** Every LLM output is a strict Pydantic model: `Analysis` (with the task list), `Plan`, `SectionContent`, `TableContent` and `ReviewResult`. Bullets and table rows share one `Item` model, which has fact fields (`owner`, `due`, `value`), a `kind` (`record`/`proposal`), a `source_quote` and a `label`.
- **Why:** If a reply doesn't match its schema, the call is retried with the exact error. Because items are structured, grounding can check each fact in code instead of re-reading prose.
- **Rejected:** Free-text LLM output parsed with regex (fragile). Separate row models per table type (more code, and grounding would need one rule per table).

Details:
- **`source_quote` on record items:** the LLM paraphrases, so checking a whole decision sentence word-for-word against the request would almost always fail. Instead, the item carries the verbatim request fragment that supports it, and code checks that fragment. Short fields (owner, date, figure) are checked directly.
- **ID patterns** (`R1`, `A1`, `T1`) are enforced by the schema, which keeps cross-references checkable.
- **`tool` is a plain string, not an enum:** an unknown tool must reach plan validation and trigger the one re-plan with feedback, not just a schema retry.
- **Schema size:** Pydantic's auto-generated `"title"` labels are stripped before sending (Analysis ~1.56K → ~1.3K tokens).
- **Known limit:** the analyze call reserves ~1.3K schema + 2.5K completion + instructions + the request, so requests longer than about 4,000–4,500 chars hit the 6.5K per-call cap and fail clearly with "context too large". The plan accepts this; the README will say so.

> **Q: How does the agent tell a real decision from an invented one?**
> A: A decision in meeting minutes is a `record` item and must carry a `source_quote` that appears in the user's request. Code checks the quote; if it isn't there, the item is removed with a warning. The LLM never decides whether its own output is grounded.

---

## Step 4: Guardrails (headline improvement)

Four layers, all plain Python, so the LLM never grades its own work:

| Layer | File | When | Effect |
|---|---|---|---|
| Input checks | `schemas.py` + `guardrails.py` | before any LLM call | Empty or too long → 422. Injection or unsafe keyword → 400. Zero tokens spent |
| Plan validation | `guardrails.py` | after analyze | Unknown tool, duplicate id, missing dependency, cycle, 2–8 tasks, unknown or uncovered requested item → one re-plan with the exact errors, then fail |
| Grounding | `grounding.py` | after tasks run | Record facts not in the request → "To be confirmed"; unsupported records removed (never relabelled as proposals); labelled proposals kept |
| Completeness + gate | `grounding.py` | before rendering | Empty required section → missing-source note (partial) or fail; unlabelled proposal, uncovered item or placeholder text → fail |

- **Decision:** In record documents (minutes), code forces decisions, actions, attendees and figures to `record`, and every owner, date and figure is checked. In planning documents the claimed kind is kept, but a claimed `record` must pass grounding. If it isn't supported, it's removed or its field becomes TBC; it is **never** downgraded to a proposal. Generated content must be a labelled `proposal`, which the gate checks.
- **Why:** The LLM's own label is what we're trying to verify, so it can't be what we trust. Plans also hold real facts (an assigned owner, an agreed deadline, an existing budget). Those must stay grounded records, not be relabelled "Proposed".
- **Fix made before Step 5:** the first version forced every task, role and milestone in a plan to `proposal`. That would have shown "Priya owns the data migration, due March 31" as "Proposed" and skipped checking its date. Covered by `tests/test_grounding.py`:
  - supported assignment → kept;
  - invented deadline on a valid quote → that field becomes TBC;
  - unsupported claimed assignment → removed;
  - labelled proposal → kept and passes the gate.
- **Each field is checked on its own:** a matching `source_quote` only proves the item exists. Owner, due and value must each appear in the request themselves.
- **Rejected:**
  - An LLM "fact-check" call: it costs tokens, and it's the same model judging itself.
  - Fuzzy or semantic matching: harder to explain and to test. Substring matching is strict and predictable. A real date written in another format becomes TBC, which is the safe failure.
- **Also:**
  - `guardrails.py` only reports problems (a list of errors) and `grounding.py` returns results objects. Neither decides the request status; `agent/pipeline.py` does.
  - A section that *had* rows and lost them all counts as empty even if an intro sentence remains, so "The following actions were agreed:" followed by nothing can't pass as content.
  - These are limited safeguards: keyword screens catch obvious attempts only. The README will say so.

> **Q: What happens if the LLM invents an owner for an action item in meeting minutes?**
> A: Grounding checks the owner against the request text. If the name isn't there, the owner becomes "To be confirmed" and a warning is returned to the user. If the whole action isn't supported by a quote from the request, it's removed. If that empties a required section, the section either gets an explicit "to be confirmed" note (when the request genuinely had no such facts, giving status partial) or the request fails.

---

## Step 5: Agent (`app/tools.py`, `app/agent/`)

Flow per request:
1. `screen_request` (0 calls)
2. **analyze** (1 call, returns the analysis and the drafted plan)
3. **validate plan**, with at most one **re-plan**
4. **execute** tasks (1 call each)
5. **ground** (code)
6. **completeness** (code)
7. **review** in chunks
8. **repair** (≤3 sections) + re-ground + **verify**
9. **gate** (code)
10. **render**

| File | Job |
|---|---|
| `tools.py` | Registry of the only two tools (`write_section`, `build_table`): typed output schema, instructions, converter to `Section` |
| `agent/prompting.py` | Shared prompt blocks (request fenced in `<request>` tags, requested items, assumptions, section JSON) |
| `agent/planner.py` | analyze + validate + one re-plan; code sets `required` |
| `agent/executor.py` | Runs tasks in dependency order; a skipped prerequisite skips the task; stops early after a required failure |
| `agent/review.py` | Packs sections into chunks that each fit the 6.5K cap, then repairs, re-grounds and verifies |
| `agent/pipeline.py` | The only place that decides success / partial / failed and the HTTP code |

- **Decision:** One LLM call per task. Each task receives the **full validated output** of the tasks it depends on, but only the **titles** of the others.
- **Why:** Small calls fit the 8K/min limit, each output is validated on its own, and a failure is pinned to one task.
- **Rejected:** One big "write the whole document" call: too large for the per-call cap, and one bad section would mean re-generating everything.
- **Context trimming:** the request, requested items, missing info, assumptions and prerequisites are essential. Only the outline of other sections may be dropped to fit the cap; if it still doesn't fit, the task fails with "context too large".
- **HTTP codes:** 200 success/partial, 400 input screen, 422 not a document request (after its single analysis call), 502 failed.
- **The response's plan list** shows the LLM's tasks plus the code steps (ground, review, repair, gate, render), each with its status, so a reviewer can see exactly where a request stopped.

Fixed while smoke-testing:
- **Execution follows document order** when dependencies allow (T1, T2, T3), instead of running every ready task in "waves".
- **LLM-facing models reject unknown fields** (`extra="forbid"`). Before this, a table-shaped reply sent to a `write_section` task was silently accepted as *empty* content. Now it triggers the precise retry. Cost: about +3% schema tokens.

Live connection test: one call through the real client returned valid JSON (200 OK), using 209 real tokens against a 474-token reservation, in 0.8 s.

### Live dry run and prompt tweaks

One live end-to-end run of standard meeting minutes, with a stub renderer:
- **Result:** success, 4 calls, 6,166 tokens, 60.8 s (55.5 s of it pacer wait), no warnings.
- **Grounding:** every decision and action came back as a `record` with an exact quote. The model wrote "To be confirmed" itself for a deadline the request didn't give.
- **Two quality gaps, fixed with prompt-only edits to `planner.py`** (no logic change):
  1. **No Attendees section.** The planner covered only what was explicitly asked. It now also adds the *standard sections for the document type*, but only when the request supplies their content, as `required=false` tasks. These are still grounded, and as optional sections they can never fail a request.
  2. **Trivial assumptions** (e.g. "location not required"). The planner now records only choices that change the content, and leaves the list empty otherwise.
- **Why prompt, not code:** these are quality preferences, not correctness rules. Correctness stays enforced in code (grounding, gate). A missing optional section isn't an error, so a code check would be the wrong tool.
- **Effect on size:** the analyze call now fits requests up to about 4,300 characters within the 6.5K per-call cap (measured locally; an estimate, not a guarantee).

> **Q: Why was the run 61 s when the calls took 5 s?**
> A: The pacer reserves each call's full completion cap ahead of time to stay under 8K tokens per minute. Real completions were smaller, so it waited for the first call to leave the 60 s window. It's a deliberate trade: slightly slower, never rate-limited, still well inside the 300 s deadline.

> **Q: Why does the pipeline stop after a required task fails?**
> A: The request is already going to fail, because a required section can't be produced. Running the remaining tasks, plus review, would only burn tokens from the 30K budget and the daily quota. They are reported as "skipped" with the reason, so the user still sees the full plan.

---

## Step 6: Word document builder (`app/docx_builder.py`)

- **Decision:** The `.docx` is built locally with python-docx from grounded `Section` objects. The LLM only ever returns JSON text. Layout:
  - title and a "type · date" line;
  - a legend line when any proposal is present;
  - one heading per section, with paragraphs, bullet items and tables (teal header row);
  - an **Assumptions** section, always present;
  - a footer.
- **Why:** The file format is deterministic and safe: no model-generated markup and no prompt-injected formatting. Grounding has already run on the exact data that gets rendered.
- **Rejected:** Asking the LLM for Markdown or HTML and converting it (formatting drifts, harder to verify), and Word templates (extra moving parts for no grading benefit).

Visible honesty in the document:
- Proposals carry a bold tag ("Proposed", "Recommended", "Assumption A1"). In tables, a **Basis** column appears whenever any row is a proposal, and record rows say "Recorded".
- "To be confirmed" values and missing-source notes are rendered exactly as they are, never hidden.

Safety and reliability:
- **File name:** `<uuid4 hex>-<ascii slug>.docx`. `is_safe_document_name()` accepts only that exact pattern, so `../secret` or `x.docx.exe` can never be served.
- **Atomic write:** save to a temp file in the same folder → reopen and verify (title matches; heading count = sections + Assumptions) → `os.replace` into place. If verification fails, the temp file is deleted and `RenderError` is raised, so a half-written or wrong file never gets a link.
- The pipeline catches `RenderError` specifically (not bare `Exception`): expected render problems become a clean "failed", while a genuine bug still surfaces as a 500 instead of being disguised.

> **Q: Why reopen the file you just wrote?**
> A: Saving without an error doesn't prove the file is right. Reopening with the same library checks that Word-readable content is there: the title and every section heading, including Assumptions. If it isn't, the user gets a clear failure instead of a broken download.

### Add-on: potential risks in planning documents

- **Decision:** In plans and proposals, the agent may add an optional "Potential Risks & Suggested Mitigations" section built from the request's context. Risks are `proposal` items labelled **Potential**; mitigations are worded as recommendations. In minutes, only risks actually discussed are recorded, unless the user asks for recommendations.
- **Changes (small, no grounding rule changed):**
  - `ProposalLabel` gains `"Potential"`, and the document legend mentions it.
  - Analyze prompt: `missing_info` is only for facts the user must supply (names, owners, dates, budgets, attendees), not for content the agent can reasonably propose (risks, mitigations). This fixes the real gap: before, missing risks became "To be confirmed" instead of a useful assessment.
  - Planner may add the risks section (`required=false` unless the user asked for risks, so it can never fail a request).
  - Content rules: never word a potential risk as a confirmed problem, and never invent company-specific facts, statistics or probabilities.
  - Record-document guidance: only risks actually discussed.
- **Focused check:** `test_potential_risk_is_kept_and_rendered_with_its_label`. A Potential risk in a plan survives grounding unchanged, passes the gate and renders as "Potential: …". The *prompt* behaviour can only be confirmed by a live run (Step 10), because FakeLLM replays scripted replies.
- **Cost:** about +140 tokens on the analyze prompt (more than first estimated). The analyze call now fits requests up to about **3,990 characters** within the 6.5K per-call cap, down from about 4,300.

> **Q: Isn't generating risks the user never mentioned "inventing content"?**
> A: Not if it's honest about what it is. Risks are proposals labelled "Potential", and the legend says labelled items are possibilities, not facts. Code still blocks invented records: names, dates, figures and decisions must come from the request. In minutes, which document what happened, risks are limited to what was discussed.

---

## Step 7: API (`app/main.py`)

| Route | Purpose |
|---|---|
| `POST /agent` | Body `{"request": "..."}` → status, message, plan with per-step status, warnings, usage, `document_url` |
| `GET /documents/{name}` | Downloads a generated `.docx` (Word MIME type, friendly file name without the uuid) |
| `GET /health` | Liveness and model name; no LLM call |
| `GET /docs` | Swagger UI, generated by FastAPI |

- **Decision:** An **app factory** `create_app(settings, pipeline)`. The real Groq client is built in the startup hook, not at import. Tests pass a FakeLLM-backed pipeline instead.
- **Why:** Importing the app or running tests never needs a key or the network, and the production path is exactly the same code.
- **Rejected:** A module-level global client (import would fail without a key, and tests would need monkeypatching).
- **`POST /agent` is a plain `def`:** the agent blocks (LLM calls, pacer sleeps), so FastAPI runs it in its threadpool and the server stays responsive. The pacer is thread-safe.
- **HTTP codes come from the pipeline:** 200 success/partial, 400 input screen, 422 bad body or not a document, 502 agent failure. A catch-all handler turns real bugs into a logged 500 with a generic message, never a stack trace.
- **Download safety:** three checks before serving:
  1. the name must match the generated pattern;
  2. the resolved path must sit directly inside `outputs/`;
  3. the file must exist.
  Anything else is 404, which doesn't reveal whether a file exists. Tested with `../../.env`, backslash traversal, wrong suffix and unknown names.
- **Checked live:** uvicorn started with the real `.env` ("Agent ready"), and `/health` and `/docs` returned 200. No `/agent` call was made.
- **Open item for Step 9:** Starlette warns that its TestClient wants `httpx2`. It affects tests only; Groq's SDK still needs `httpx`.

> **Q: Why return 404 instead of 400 for an unsafe file name?**
> A: A 400 tells an attacker "your traversal attempt was noticed and parsed". A 404 gives no information beyond "not here". Valid names are 32 random hex characters plus a slug, so they can't be guessed either.

---

## Step 8: Chat UI (`static/`)

- **Decision:** One static page (`index.html`, `style.css`, `app.js`) in plain HTML/CSS/JS, served by FastAPI at `/` after the API routes. It's a chat, not a form: one text box (Enter sends, Shift+Enter adds a new line), two example chips (standard minutes, complex project plan) and a dark theme with a teal accent.
- **Why:** No build step, no framework and no extra server, so a reviewer runs one command and opens `localhost:8000`. The API stays the product; the UI is a thin client over `POST /agent`.
- **Rejected:** React/Vite (a build toolchain for one screen), Streamlit/Gradio (a second server and a different look), and a form with separate fields (the product takes a free-text request).

What each reply card shows:
- the status badge, title and message;
- a **Download Word document** button (success/partial only);
- the plan, with ✓ / ✕ / – per step (LLM tasks and code steps, each with its tool tag and failure reason);
- collapsible warnings, and usage (calls, tokens, seconds, failed attempts).
While a request runs, a spinner shows the elapsed seconds and explains that rate-limit pacing can take a minute or more.

Small but deliberate:
- **No `innerHTML`:** every server or LLM string goes through `textContent`, so a request or model output containing HTML can't inject script into the page.
- **The counter uses the server's limit:** `/health` now returns `max_request_chars`, so the UI never carries its own copy of 6,000. Send is disabled when the box is empty, too long, or a request is running.
- **All error shapes handled:** agent results (200/400/422/502), FastAPI validation errors (`detail` list) and network failure each get a clear card.
- Accessible basics: `aria-live` on the chat, labelled controls, visible focus rings, reduced-motion support and a mobile layout.

**Verified:** page, CSS and JS served (200), `app.js` passes `node --check`, and API checks and traversal 404s are unchanged with the UI mounted at `/`. Claude in Chrome wasn't connected, so the visual check is left to the user on a FakeLLM preview server (port 8001, no tokens), with a real-model check in Step 10.

> **Q: Why does the UI fetch the character limit from `/health` instead of hard-coding 6000?**
> A: One source of truth. If the limit changes in `.env`, the server and the UI agree automatically. A copied constant would silently drift, and the UI would let users type requests the server then rejects.

### UI add-on: Lavender name, greetings and off-topic replies (user request, UI only)

- **Decision:** The UI is named **Lavender**, with the welcome line "Your document generating assistant. What can I do for you?". The backend, Swagger title and Word footer are unchanged. Short small-talk messages (greetings, "how are you", thanks) get a natural reply chosen in the browser. Any other non-document request still goes to the agent; when it returns its "not a document request" 422, the UI shows a polite reply asking the user to use it for documents and explaining that Puneet would need to add new skills for anything else.
- **Why:** Small talk is answered without calling Groq, which saves one call of about 3–5K tokens per greeting. Off-topic detection stays with the LLM, which understands meaning; a keyword list can't. All replies are fixed text, so they read naturally and can't be changed by a prompt injection.
- **Rejected:** a chat mode in the LLM (needs a second prompt path and conversation memory, both outside the plan), and keyword-based off-topic detection (would wrongly reject real document requests).
- **Safety of the greeting check:** a message counts as small talk only if it has 8 words or fewer and *every* word is on a short list, so "hi, write meeting minutes for Monday" still goes to the agent. Checked with 12 cases in a Node script; `node --check` passes.

> **Q: Why is a greeting handled in the browser but an off-topic question handled by the LLM?**
> A: A greeting is a tiny, closed set of words, so an exact word list is safe and free. "Off-topic" is open-ended and needs meaning, so the LLM decides, and the UI only turns its answer into a friendly reply.
- **Icon:** a hand-drawn SVG lavender sprig (`static/lavender.svg`) used as the favicon, the top-bar logo and the welcome image. It's a small text file, so there are no image or licence concerns and it stays sharp at any size. The rest of the theme stays teal.

## Fix: budget limits sized for the Groq free tier

**What happened (live run):** a complex CRM cloud migration request produced an 8-section plan. After the plan call, T1–T6 and one failed attempt (8 LLM calls, 18,064 tokens, 242 s), T7 couldn't start because the 300 s deadline minus the 60 s call timeout left no room. T7 was required (the user asked for risks), so the run correctly failed, but only after spending most of the budget.

**Root cause:** the limits didn't match the rate limit. Each call reserves its prompt plus the full 2,000-token reply cap, so with a 7,500-token window the pacer allows about **two section calls per minute** in practice. An offline simulation with the real `TokenPacer` and a fake clock (no API calls) reproduced the stop near task 7. It estimated that 8 sections plus a review need about 33K tokens and about 7 minutes, more than 30K and 300 s.

- **Decision:**
  - `MAX_PLAN_TASKS` 8 → **6**, and the planner (and re-planner) groups closely related requested items into one section (e.g. risks with mitigations, decisions with the changes required) and lists every grouped item in `covers`;
  - `REQUEST_DEADLINE_S` 300 → **480**;
  - `REQUEST_TOKEN_CEILING` 30,000 → **40,000** (a hard maximum, not expected usage);
  - `LLM_CALL_TIMEOUT_S` 60 → **30** (real calls take about 5–15 s);
  - the UI waiting message now says larger documents can take several minutes.
- **Why:** an oversized plan is now rejected by the existing plan check and grouped by one re-plan **before any section is written**, instead of failing after four minutes. Plan validation still rejects a plan that drops a requested item, so grouping can't lose content.
- **Simulated estimates (not measurements):** a clean 6-section run takes about 250 s and about 20K tokens; with one failed attempt and one repair, about 430 s and about 31K tokens. Real runs will vary with reply length and Groq latency.
- **Rejected:** raising only the deadline and ceiling (8-section runs would still need about 7 minutes and come close to 40K); a smaller reply cap (in the simulation it didn't change the two-calls-per-minute pattern, and it increases cut-off replies); a separate cost-estimating check before execution (the plan-size limit plus re-plan achieves the same early stop with no new code).
- **Trade-off:** large documents take several minutes on the free tier, and Groq's 200K tokens per day allows only a handful of large runs a day. On a paid tier these are `.env` values.
- **Side effect:** the grouping instructions added about 140 tokens to the analyze prompt, so the analyze call now fits requests up to about **3,600 characters** (was about 3,990) within the 6,500-token per-call cap.
- **Tests:** `tests/test_plan_limits.py` (5 tests) covers the free-tier defaults, rejection of a 7-task plan, a grouped plan that keeps every item, rejection of a grouping that drops an item, and a FakeLLM pipeline run where a 7-task plan is re-planned into 6 before any section call. 10/10 tests pass.

> **Q: How did you choose 6 tasks and 480 seconds?**
> A: From the provider's rate limit, not by guessing. I simulated the real pacer offline: it allows about two section calls per minute on the free tier, so 6 sections plus a review and one repair fit in 480 s with room to spare, while 8 sections didn't fit in 300 s, which is what the live failure showed.

### Fix: a re-plan that still has too many tasks is merged in code

**What happened (live run with the 6-task limit):** the complex CRM request failed at planning: "The plan was invalid after one re-plan: The plan must have 2-6 tasks; it has 7." No sections were written.

**Checked first (offline, FakeLLM):** both prompts already receive the effective limit from settings ("a plan of 2-6 tasks", "list of 2-6 tasks"), and the re-plan receives the exact error ("The plan must have 2-6 tasks; it has 7."). A FakeLLM replay of two 7-task plans reproduced the same 502. The wiring was correct; the model just didn't follow the limit.

- **Decision:** after the re-plan, if the plan is still over `MAX_PLAN_TASKS`, code merges neighbouring tasks that use the same tool, starting from the end, until it fits. The merged task gets the title "A & B", combined covers and dependencies, and is required if either task was. Other tasks' dependencies are pointed at the merged task. The plan is then validated as usual. A warning is logged.
- **Why:** an LLM is unreliable at meeting an exact count, so the hard limit is enforced by code. The model still gets its re-plan, and code only steps in if that doesn't fit. Combining covers means no requested item can be lost, and validation still rejects any plan that leaves one uncovered.
- **Rejected:** raising the limit (the budget math sets it); a second re-plan (another LLM call with no guarantee); dropping optional sections (loses content); merging tasks with different tools (a table and a prose section can't share one tool call).
- **Limitation:** merging is by position, not meaning. Neighbouring sections are usually related (e.g. "Risks & Mitigations" and "Decisions Needed") but not always. If no neighbouring pair shares a tool, the plan still fails with a clear error.
- **Tests:** 3 new tests in `tests/test_plan_limits.py`: merging keeps every covered item; dependencies are redirected and tools are never mixed; and a regression test replaying the live failure (both plans with 7 tasks), which checks the prompts carry the limit and error and the run succeeds with 6 sections covering R1–R7. 13/13 tests pass.

> **Q: Why not just trust the re-plan prompt?**
> A: The prompt already had the exact limit and error, and the model still returned 7 tasks. Hard rules belong in code: the LLM makes the meaningful grouping when it can, and code guarantees the limit when it doesn't.

### Live rerun of the complex CRM request (after the merge fix)

**Actual result (one run, measured):** HTTP 200, **success**, 6/6 sections, **11 LLM calls (2 failed attempts), 23,941 tokens, 364.4 s**, within the 480 s deadline and well under the 40K maximum. This is consistent with the simulated estimates (about 250 s/20K clean, about 430 s/31K worst case). The response doesn't show whether the code merge was used: one call beyond analyze + 6 sections + review + 2 failed attempts was either a re-plan or a second review chunk.

**Coverage of the requested topics (checked by reading the .docx):**

| Requested | Covered? |
|---|---|
| Feasibility | Yes: "unlikely within two weeks without scope reduction" |
| Conflicting requirements | Yes, but thin: one bullet (zero budget vs 24/7 support and no downtime) |
| Labelled planning assumptions | Yes: A1–A3 in their own section and in the automatic Assumptions section |
| Phases | Yes: 6 phases over 14 days |
| Responsibilities by role | Yes: 5 roles |
| Timeline | Yes: day-by-day due dates (as bullets, not a table) |
| Risks and mitigations | Yes: 3 risks, each with a mitigation |
| Decisions needed before execution | Yes: 3 decisions |
| Changes needed to make it achievable | Weak: one recommendation (pilot a non-critical module first) |
| Vendor evaluation (stated requirement) | Yes: its own section |

**Quality issues found (not caught by the review step):**
1. **Contradictions between sections:** the vendor decision is due Day 1 in the risks section but takes Days 3–5 in the phases. The executive summary recommends a pilot of one module, but the phases plan a full production migration on Day 10.
2. **Requirements restated as lines:** "Require no downtime during migration", "Identify decisions needed before execution" and similar appear as plain, unlabelled lines. The model wrote them as record items quoting the request, so grounding accepted them.
3. **Loose assumption references:** some items cite the wrong assumption (e.g. the conflicting-requirements bullet is tagged "Assumption A2", which is about the cloud provider).

Not fixed yet; recorded so any fix is a deliberate, separate decision.

### Prompt fixes for contradictions and assumption references (fixes 1 and 3)

- **Decision:**
  - **Dependencies:** the planner sets `depends_on` when sections share dates, phases, scope or decisions (e.g. risks, decisions or the summary depend on the phases/timeline section), so the dependent section receives that section's content.
  - **Review:** the contradiction rule now names concrete cases ("different dates, order, scope or decisions for the same phase, deliverable or choice"). "Unsupported fact" now includes "an item citing an assumption that does not support it".
  - **Labels:** the content rule now says every proposal must have a visible label and that `assumption_id` is used only when that specific assumption supports the item. The `Item` schema descriptions for `label` and `assumption_id` were changed to match, because the old description ("required unless assumption_id is set") encouraged decorative assumption IDs.
- **Why:** the live CRM run showed sections written without seeing each other (the vendor decision due "Day 1" vs vendor selection on "Days 3–5") and assumption IDs used as labels.
- **Rejected:** automatically removing items that repeat request text (fix 2). It could delete legitimate constraints or recorded decisions, so those lines remain a known quality issue.
- **What is verified vs not:**
  - *Verified by code tests:* nothing new; these are prompt-only changes. The 17 existing tests and 6 smoke scripts still pass, which shows the changes broke nothing.
  - *Not verified:* whether Groq now sets these dependencies, avoids contradictions, uses only relevant assumption IDs and always adds a label. Only a live run can show that, and none has been done.
  - *Unchanged in code:* the gate still accepts a proposal that cites a known assumption without a label, and the renderer shows such items as "Assumption A1: …", so they are still visibly marked.
- **Cost (estimate):** about 76 more tokens in the analyze prompt (measured with the estimator), so the analyze call now fits requests up to about **3,450 characters** (was about 3,600). About 60 more tokens on each section and repair call (estimated from character counts). Sections that depend on the timeline also receive its content, about 600–900 tokens each.

> **Q: Why prompt changes here, when the task limit was enforced in code?**
> A: The task limit is a hard rule that code can count. Whether two sections contradict each other, or whether an assumption really supports an item, requires understanding the text, which code can't judge reliably. So the writer gets the right context and instructions, and the reviewer is told exactly what to look for. That makes these problems less likely but doesn't guarantee they're gone; a live run is the only way to check.

### Final gate: every proposal needs an explicit label

- **Decision:** `check_gate` now fails any proposal item without a label (Proposed, Recommended, Potential or Illustrative), even if it cites a valid assumption ID. An assumption ID explains a proposal's basis but no longer replaces the label. Record items are unaffected; they never need a label.
- **Why:** this aligns the code with the updated content rule and schema description, so the prompt, the reviewer ("unlabelled_proposal") and the gate all apply the same rule.
- **Trade-off:** the gate is all-or-nothing, so one unlabelled proposal that survives review and repair now fails the whole request (no document). Before, an assumption ID was enough. The reviewer's "unlabelled_proposal" check and the repair step are the chance to fix it first. Whether Groq now labels every proposal is **not verified**; no live run has been done.
- **Tests (code-verified):** in `tests/test_grounding.py`: a proposal with a valid assumption ID but no label fails; a labelled proposal passes both with and without an assumption ID; a record without a label passes. 21/21 tests pass; the 6 smoke scripts pass.

## Step 9: Tests (`tests/`, pytest + FakeLLM)

- **Decision:** the scratch smoke scripts became 82 pytest tests in 8 files, all offline. FakeLLM returns scripted replies, a fake clock makes pacing instant, and every test uses `Settings(_env_file=None)`, so results don't depend on anyone's `.env`. Shared pieces: `conftest.py` (settings, clock, client and pipeline factories), `sample_data.py` (scripted replies), `fakes.py` (the clock).
- **Why:** a reviewer can run `pytest` with no API key and see every guardrail and failure path proven in about a second. Scripts in a temp folder prove nothing to them.
- **Rejected:** live-API tests (slow, cost tokens, not repeatable); mocking deep inside the Groq SDK (FakeLLM sits at our own `Transport` boundary, so the real retry, pacing and budget code runs); installing `httpx2` to silence Starlette's TestClient warning (a new dependency for a warning; filtered in `pytest.ini` instead).

| Plan test group | Where |
|---|---|
| 1. Empty / too long / injection → 0 calls; off-topic → 1 call | `test_api.py`, `test_pipeline.py`, `test_guardrails.py` |
| 2. Invalid plan → one re-plan → failed; optional covering task forced required | `test_guardrails.py`, `test_pipeline.py`, `test_plan_limits.py` |
| 3. Required failed **or skipped** → 502 no link; optional → partial; prerequisite output in prompt | `test_pipeline.py` (includes a regression for the live deadline skip) |
| 4. Bad JSON → retry counted; truncated → failed attempt; 413 → not resent | `test_llm.py` |
| 5. Pacer waits; deadline / ceiling → call not made; over cap → not sent | `test_llm.py` |
| 6. Grounding: minutes TBC / removal; plan proposals; labels; unknown assumption | `test_grounding.py` |
| 7. Completeness: note + partial; otherwise failed; nothing substantive → failed | `test_completeness.py` |
| 8. Review: chunks within cap; oversized section → failed; repair + verify; unresolved → failed; review can't finish → failed | `test_pipeline.py` |
| 9. Gate / render failure → no link; docx reopens with headings + Assumptions; traversal rejected | `test_pipeline.py`, `test_docx.py`, `test_api.py` |

**Result:** 82 passed in about 1.1 s, no warnings.

**Known wrinkles (honest notes):**
- `AgentRequest` reads the request-length limit from the global `get_settings()` (so from `.env`), not from the app's settings, so the "too long" API test uses that value.
- One docx test calls the private `_save_verified` to force a verification failure, because it's the only way to prove a failed save leaves no file behind.
- These tests prove the code's behaviour, not Groq's: prompt quality (contradictions, labels, assumption use) can only be checked live.

> **Q: If the tests use a fake LLM, what do they actually prove?**
> A: Everything except the model's writing quality. The real retry, pacing, budget, grounding, review, gate, rendering and API code runs; only the network call is replaced. So "a required section skipped at the deadline returns 502 with no link" is proven by the code. "Groq writes consistent sections" isn't, and that's what the live runs in Step 10 check.

## Step 10: Live demos, fixes they exposed, and the README

Two required live demos were run through the real API, one call at a time. Each attempt is saved in its own `samples/attempt-N/` folder with the exact request, the JSON response and the Word file; earlier attempts are kept. Every failure was reported and approved before the next live call.

### Fixes found by the live demos

| Attempt | What went wrong | Fix | Type |
|---|---|---|---|
| Demo 1, attempt 1 (partial) | No Summary section; Attendees and Decisions each repeated all 8 records | **A.** Content rule: write only what belongs under this section's heading; prerequisite sections are for consistency, never copied. **B.** Planner: each explicitly requested section gets its own task with that item in `covers`, unless grouping is needed for the limit. **C.** Review: substantial duplication or content under the wrong heading is material; a brief restatement of key decisions in a summary is fine | Prompt |
| Demo 2, attempt 2 (502) | The planner added an unrequested "Conclusion", required by default; the repair emptied it, failing the whole run | **D.** `enforce_required`: a task is required **if and only if** it covers a requested item. **E.** Planner: if the user specifies a section count, plan exactly that many | D code (tested), E prompt |
| Demo 2, attempt 3 (incomplete) | Roles all "To be confirmed"; Assumptions section duplicated | **F.** Planning guidance: unknown team members don't stop role suggestions (job functions, never names, never implying staff are available); roles aren't `missing_info`; the content rule no longer forbids suggested owners in proposals. **G.** `Analysis.assumptions_cover`: requested items the automatic Assumptions section fulfils, counted by validation and the gate only when assumptions exist; a planned task that is only "Assumptions" is folded into the automatic section. Review: "To be confirmed" doesn't satisfy a request for suggested roles, and a missing requested item is always material | F prompt; G code (tested) + prompt |

- **Why:** each fix targets the specific failure seen, at the smallest layer that can reliably fix it: code where a rule can be checked (required flags, coverage, no duplicate section), prompts where judgement is needed (scope, roles, section count).
- **Rejected:** automatically deleting lines that repeat request text (could delete legitimate constraints or recorded decisions); weakening the gate or raising budgets to force success; a second Assumptions mechanism outside the existing automatic section.
- **Code-verified (offline):** required-from-covers (2 tests), assumption coverage in validation and the gate, schema checks on `assumptions_cover`, folding (including "Risks and Assumptions" and no-assumptions cases left untouched), and pipeline regressions for the extra "Conclusion" (now partial, not failed) and the duplicated Assumptions section. **92/92 tests pass.**
- **Live-verified only:** scope, roles, section count and review behaviour (the prompt fixes). Demo 1 attempt 2 and demo 2 attempt 4 show them working once each, which is evidence, not a guarantee.
- **Cost:** the planning call grew with each fix. Measured with the estimator, it now fits requests up to about **2,825 characters** (it was about 3,990 at Step 5), while the API still accepts 6,000. Recorded as a limitation.

### Accepted results (measured)

| Demo | Attempt | Status | Calls | Tokens | Duration |
|---|---|---|---|---|---|
| Meeting minutes | `attempt-2` | success | 6 | 9,344 | 120.7 s |
| Feedback-pilot proposal | `attempt-4` | success | 5 | 10,590 | 123.7 s |

Review notes (thin summary, empty "Value" column, an echoed request line, redundant role bullets, loose assumption citations, likely more than one page) are in the README. The one-page requirement is **not enforced** by the agent and was estimated from the word count (572 words), not measured.

> **Q: Your first demo runs failed. Isn't that a problem?**
> A: That's what the live runs were for. The offline tests prove the code's rules; the live runs showed where the model's behaviour didn't match the request. Every failure was honest (partial or 502 with a reason, never a bad document marked success), and each fix went to the smallest layer that could reliably solve it, with a regression test where code changed.

## Fix: named owners from the request were flagged as invented

A user-run live request (customer-feedback pilot, owners Abhinav, Nikita and Raghav) failed with 502. The action plan correctly used the three names from the request, but the review flagged them as material ("use job functions instead of named individuals"). Repair didn't resolve it, so the required section failed.

**Cause:** `PLANNING_GUIDANCE` contradicted itself. It called assigned owners records, then said an owner is "never a named person". Fix F (attempt 3) had added that wording to stop invented names, and the review read it as a ban on all names.

**Fix (prompt only, two lines):**
- `PLANNING_GUIDANCE`: "never invent a named person (people named in the request keep their names)".
- `REVIEW_PROMPT`: "Names the request gives (e.g. assigned owners) are records, not an issue."

- **Why:** this is a judgement rule for the model, so it belongs in the prompt. The grounding code already accepts names that appear in the request, so no code change was needed.
- **Rejected:** dropping the review's material severity for quality issues (weakens a check); removing the job-function guidance (demo 2 needs it when no owners are given).
- **Code-verified (offline):** 92/92 tests pass (no code paths changed).
- **Not yet verified:** whether the review stops flagging requested names. Only one live rerun of the same request can show this.

> **Q: How did a rule meant to prevent hallucination cause a failure?**
> A: It was worded too broadly. "Never a named person" was meant to stop invented names, but the reviewer applied it to real names from the request too. The fix says exactly what's forbidden: inventing a person. Names the user gives are records, the same as dates they give.

## Fix: planning call invented requested-item IDs for stated unknowns

The same pilot request, rerun by the user, failed at the analyze call: "missing_info refers to unknown requested items: R6, R7, R8, R9", three times. No section was written. This is unrelated to the names fix (that changed only the section and review prompts).

**Cause:** the request lists unknowns that aren't requested items (team availability, existing tools, customer data). The prompt said `missing_info` holds requested items without facts, but never said where other unknowns go, so the model invented IDs for them. The schema check rejected that correctly; the retry feedback named the bad IDs, but the model repeated the mistake.

**Fix (prompt only, one sentence in step 5 of `ANALYZE_PROMPT`):** "Each missing_info item_id must be one of your requested_items ids; unknowns that are not requested items (e.g. team availability or existing tools) belong in assumptions, not missing_info."

- **Why:** the check is right; the model needed to know where stated unknowns belong. Labelled assumptions are also what such a request asks for.
- **Rejected:** having code silently drop unknown IDs (weakens a check and hides the unknowns instead of turning them into assumptions); more retries (the same feedback had already failed twice and each retry costs a full analyze call).
- **Cost:** the planning call now fits requests up to about **2,636 characters** (was about 2,825), measured with the estimator. README updated.
- **Code-verified (offline):** 92/92 tests pass; the existing schema tests already prove unknown IDs are rejected.
- **Not yet verified:** whether the model now puts these unknowns in assumptions. Only a live rerun can show it.

> **Q: Why didn't the retry with the error message fix it?**
> A: The feedback said *what* was wrong (unknown IDs) but not *where the information should go*. The model still wanted to record the unknowns somewhere and had no rule for it. Retries fix formatting slips; a missing rule needs a prompt fix.

## Fix: review asked for an "Assumption" label the schema doesn't allow

A user-run live request (knowledge-sharing session plan) failed with 502: the review flagged the 5-day table as material because the chosen topic and duration were labelled "Proposed" instead of "clearly labelled as assumptions", as the request asked. Repair couldn't fix it, so the required section failed (11 calls, 24,099 tokens, 361 s). Both earlier fixes held: planning passed and the named owners weren't flagged.

**Cause:** an impossible review demand. "Assumption" isn't one of the four proposal labels. Assumptions become visible through the automatic Assumptions section and through an item's `assumption_id`, which renders as "Proposed / Assumption A1". The review prompt didn't know that, so it asked for a change the repair's schema can't produce.

**Fix (prompt only, two sentences):**
- `REVIEW_PROMPT`: assumptions are shown by the Assumptions section and by citing `assumption_id`; "Assumption" isn't an item label, so the fix for "label this as an assumption" is to cite its id.
- `CONTENT_RULES` (writer and repair): when the user asks for a choice to be labelled as an assumption (e.g. a chosen topic or duration), cite that assumption's id on the item.

- **Why:** the first sentence turns an unfixable issue into a fixable one (repair can set `assumption_id`); the second gets it right first time and saves a repair call. The planning call is unchanged, so its capacity (about 2,636 characters) is unchanged.
- **Rejected:** adding "Assumption" as a fifth label (duplicates the assumption-ID mechanism and changes the schema and gate); relaxing the review (weakens a check); rewording the request to avoid the failure (hides a real gap).
- **Code-verified (offline):** 92/92 tests pass (no code paths changed).
- **Not yet verified:** whether the writer cites the ids and the review accepts them. Only a live rerun can show it.

> **Q: How do you stop a self-review loop from demanding something impossible?**
> A: The reviewer must know the same output contract as the writer. Here it didn't know how assumptions are displayed, so it asked for a label that doesn't exist. I gave it the contract in one sentence, so every issue it raises is one the repair can actually fix.

## Note: free-tier daily quota and the gpt-oss-20b fallback

A user-run rerun stopped with "rate-limit wait would pass the deadline". Groq's console showed two 429s after about 104K tokens in 50 minutes; the account limits page confirms `gpt-oss-120b` allows **200K tokens per day** (also 30 requests per minute, 1K requests per day, 8K tokens per minute). The agent behaved as designed: it honoured retry-after, saw the wait wouldn't fit the deadline and stopped with no document.

- **Change:** documentation only. `.env.example` and the README now note the daily quota and that `GROQ_MODEL=openai/gpt-oss-20b` is a drop-in fallback with its own quota. No code, limits or defaults changed; the default stays 120b.
- **Why 20b:** same model family, supports JSON mode and `reasoning_effort`. Rejected: `allam-2-7b` (6K TPM is below the 6,500-token per-call cap), `qwen/qwen3.8-27b` (untested with the reasoning parameters we send).
- **Caveat:** results on 20b aren't comparable to the accepted 120b demos; record them as 20b runs.

> **Q: What happens when the provider's daily quota runs out mid-request?**
> A: Groq returns 429 with a retry-after. The client waits only if the wait plus one call's timeout fits the request deadline; otherwise the task is skipped, a required task fails the request with a clear reason, and no partial document is served. The model is a setting, so switching to another quota needs no code change.

## Fix: "To be confirmed" only where it matters, and the meeting date in minutes

A user-run minutes request on `gpt-oss-20b` produced correct facts (the missing deadline was "To be confirmed"), but every decision showed "Owner: To be confirmed; Due: To be confirmed; Value: To be confirmed", and the meeting date (a fact in the request) appeared nowhere.

**Cause:** the content rule said to fill owner, due and value only when stated, "otherwise write 'To be confirmed'", so the model applied it to fields that don't apply to a decision. The planner's standard-sections hint for minutes mentioned attendees but not the meeting date.

**Fix (prompt only, two sentences):**
- `CONTENT_RULES`: write "To be confirmed" only for a field that matters for the item (e.g. an action's owner or deadline); leave fields that don't apply (e.g. owner or value on a decision) empty.
- `ANALYZE_PROMPT`: the standard-sections example for minutes is now "meeting details such as the date and attendees".

- **Why:** both are judgement rules. Grounding is unchanged: it still turns any unsupported stated field into "To be confirmed", and leaves empty fields empty.
- **Skipped on recording day:** an optional `LLM_TEMPERATURE` setting for more consistent output. It's a code change that couldn't be checked live before recording.
- **Cost:** the planning call now fits requests up to about **2,599 characters** (was about 2,636), measured with the estimator.
- **Code-verified (offline):** 92/92 tests pass. **Not yet verified:** the effect on live output.

> **Q: Why does a decision not need "To be confirmed" for its owner?**
> A: "To be confirmed" flags a fact the reader needs and the request didn't give, like an action's deadline. A decision has no deadline or value by nature; marking those fields TBC adds noise and makes the document look broken.

## Fix: explicit judgement rules for the smaller model

A user-run complex request (document migration with a 2-week vs 3-week conflict) on `gpt-oss-20b` had the right structure and labels but wasn't presentable: it echoed an instruction ("Decide how to handle the timeline conflict") as an item, assumed IT's review "can be compressed" (assuming the conflict away), restated request facts as assumptions (the deadline, Abhinav as lead), invented "a dedicated IT sub-team", and called Abhinav "he".

**Cause:** these are judgement rules a larger model infers but our prompts never stated. Code can't check them: grounding verifies facts and labels, not whether a conflict was resolved sensibly.

**Fix (prompt only, two sentences):**
- **A.** `ANALYZE_PROMPT` step 6: never restate a fact from the request as an assumption, and never assume away a stated constraint (e.g. that a stated duration can be shortened).
- **B.** `CONTENT_RULES`: never turn the user's instructions into items, never imply people or teams are available unless the request says so, and refer to people by name or role, not gendered pronouns.

- **Also:** the demo request was reworded to state the constraint ("the review must not be skipped") and ask for "suggested owner roles". This clarifies the request; it doesn't ask for less.
- **Rejected:** code that deletes items matching request text (rejected earlier: it could delete legitimate constraints).
- **Cost:** the planning call now fits requests up to about **2,453 characters** (was about 2,599), measured with the estimator.
- **Code-verified (offline):** 92/92 tests pass. **Not yet verified:** the effect on live output.

> **Q: Your agent needed more rules on the smaller model. Is that a weakness?**
> A: It's expected. Smaller models follow explicit rules well but infer implicit ones poorly. The code guardrails (facts, labels, coverage) held on both models; only the judgement quality changed, and that's what prompts are for.

## Fix: duplicate records across sections, and clean table columns (code)

The rehearsal minutes on `gpt-oss-20b` succeeded (5 calls, 9,895 tokens, 121 s) with correct facts, the meeting date and Priya's deadline "To be confirmed", but weren't presentable: "Meeting Details" repeated both decisions and all three actions that had their own sections, and the action table's headers were the raw field names `text | owner | due | value`, with an empty value column.

**Why code this time:** the prompt already says "write only what belongs under this section's heading" and the review treats duplication as material, but the smaller model followed neither reliably. Both problems are mechanically checkable, so code fixes them every time.

**Fix:**
- `remove_duplicate_records` (grounding, run after review and before the gate): a record that appears in several sections (same type, and the same source quote or one text containing the other) is kept only in the section where items of its type make up the largest share. Ties keep both copies; proposals are never removed; a section never loses all its structured items.
- Renderer: owner/due/value columns appear only when a row uses them, and a header that just echoes the field name ("text", "owner") becomes "Item", "Owner", and so on. This removes the README limitation about empty labelled columns.

- **Rejected:** stronger prompt wording (already present and ignored by the smaller model); removing every repeated item (a brief restatement in a summary is legitimate, so ties are kept); deleting text that repeats the request (rejected earlier, a different rule).
- **Code-verified (offline):** 97/97 tests pass, including the live minutes case (a restated decision without its leading "the" still matches), ties, never emptying a section, proposals untouched, and the column headers.
- **Not yet verified live:** a rehearsal rerun of the minutes request.

> **Q: How do you decide which copy of a duplicated item to keep?**
> A: By where it fits best, measured mechanically: the section where that item type is most concentrated. A decision in a section that is all decisions belongs there, not in a mixed "details" section. On a tie I keep both copies rather than guess.

## Fix: verification review saw one section and reported the rest of the document as missing

The third minutes rehearsal on `gpt-oss-20b` failed (7 calls, 12,623 tokens, 181 s): after "Action Items" was repaired, the verification review, which is shown only the repaired section, reported that the meeting date, attendees and decisions were missing. They were in "Meeting Details" and "Decisions"; the reviewer simply couldn't see those sections.

**Why:** the first review shows all sections together, but verification re-reviews only the repaired ones, with the full request as context. With no view of the rest of the document, the model judged one section against the whole request.

**Fix (code + one prompt sentence):** every review call now lists the headings of the document's sections it isn't shown ("Other sections of the document (not shown): Meeting Details, Decisions"), and the review prompt says to judge `missing_requested_item` only against the requested items listed for the shown sections; content in another section isn't missing.

- **Rejected:** ignoring `missing_requested_item` during verification (it would weaken a check); showing every section in verification (more tokens on every repair, and the per-call cap could split them anyway).
- **Code-verified (offline):** 98/98 tests pass; a new test checks that the first review lists no "other sections" and the verification call names them. **Not yet verified live:** a rehearsal rerun.

> **Q: How did you find a bug that only appeared live?**
> A: The run card showed which step failed and why. The issue named content that was in the document, so the reviewer lacked context, not the document lacking content. The fix gives the reviewer that context instead of loosening the check.

## Fix: review invented a label rule for decisions

The first migration-plan rehearsal on `gpt-oss-20b` failed (13 calls, 27,858 tokens, 421 s, 3 failed attempts). The review flagged "Management Decisions Required" as `unlabelled_proposal` because its decision items were labelled "Proposed" "instead of the required 'proposal' label", and warned elsewhere that "decision items should not have a proposal label". Neither rule exists: "proposal" is a kind, not a label, and a decision management still has to make is exactly what a labelled proposal is for. The repair couldn't fix an issue that wasn't there, so the run failed.

**Fix (prompt):** the review prompt now names the valid labels ("Proposed", "Recommended", "Potential", "Illustrative"), says they apply to any item type, and says a decision the user still has to make carries one of them correctly.

- **Rejected:** dropping `unlabelled_proposal` issues in code when every item has a label (the issue also covers recommendations worded as agreed in paragraphs, so that would weaken a check).
- **Code-verified (offline):** 99/99 tests pass; a new test checks that the review prompt names every label in the schema, so the two can't drift apart. **Not yet verified live:** a rehearsal rerun.

> **Q: Why does the reviewer need to be told the labels when the schema already enforces them?**
> A: The schema constrains what the writer outputs, but the reviewer only sees JSON and the prompt. Without the list, the smaller model guessed a rule. Giving every LLM step the same vocabulary as the code removes the guess.

## Fix: a value field that only repeats the owner (code)

The second migration-plan rehearsal on `gpt-oss-20b` **succeeded** (12 calls, 21,532 tokens, 304 s; the review repaired T3 and T4). The content was presentable: a proposed way to handle the 2-week vs 3-week conflict, three labelled phases, two risks with mitigations, and proposed management decisions, all labelled and with no confirmed dates. One rendering problem looked like a bug: each phase line read "Owner: Abhinav; Due: To be confirmed; Value: Owner: Abhinav (Project Lead)", with the owner repeated in `value`.

**Fix (renderer):** a `value` that contains the item's owner is not shown, in item lines or in tables (and a column with nothing left to show is hidden as before).

- **Rejected:** a prompt rule about the `value` field (a smaller model may ignore it, and this is mechanically checkable); clearing `value` in grounding (the data is correct, it's only redundant on screen).
- **Code-verified (offline):** 100/100 tests pass, including the live case as an item line and as a table row.
- **Seen, not fixed:** the run produced no assumptions, so the plan says "No planning assumptions were needed" and doesn't mention the unknowns the request names (document count, storage tool, IT availability).

> **Q: Why fix this in the renderer, not the model?**
> A: The model's data was correct, just redundant. Presentation rules belong in the presentation layer, where they apply every time without spending tokens.

## Request change: ask for assumptions in the complex demo

The successful migration-plan run had an empty Assumptions section ("No planning assumptions were needed") although the request names three unknowns. The complex demo is meant to show the agent making reasonable assumptions, so the request now adds: "State your assumptions about the unknowns."

- **Why the request, not the prompt:** the analyze prompt already says unknowns belong in assumptions; the smaller model skipped it. As an explicit request, it becomes a requested item, and the completeness gate checks that assumptions cover it.
- **Cost:** the request is about 700 characters, well under the planning capacity of about 2,453.
- **Not yet verified live.**

**Update (time limit):** the first run with the assumptions sentence ran out of time (7 calls, 14,965 tokens, 447 s; a repair of the phases section couldn't start before the 480 s deadline). Free-tier waits made each call slow. The deadline was not raised. Instead, the request drops "list the decisions management must confirm": one section fewer means fewer calls and less time, and that section caused the earlier label confusion. The request still has a conflict (2 vs 3 weeks), missing information (three unknowns), and asks the agent to choose the approach and state its assumptions.

**Update (overlapping sections):** the 3-section request succeeded (8 calls, 18,115 tokens, 302 s) and the Assumptions section now named the unknowns, but it wasn't presentable. "Timeline Conflict Resolution" contained its own three phases and two risks, which duplicated and contradicted the later sections (different phase names and owners), and it echoed the instruction "Suggest a realistic way to handle the timeline conflict" as an item. The writer already gets the document outline and the rule "write only what belongs under this section's heading"; the smaller model ignored both. These were proposals, so the duplicate-record cleanup (records only) correctly didn't touch them. The request now asks for "three phases ... that handle the timeline conflict realistically", so there is no separate conflict section to overlap with the phases.
- **Rejected:** a duplicate cleanup for proposals (proposals are reworded freely, so matching them is unreliable and could delete legitimate content); a stronger prompt rule (the existing one was ignored).

**Update (plan with one task):** the merged request failed at planning: "The plan must have 2-6 tasks; it has 1", even after one re-plan. The likely cause (no server log was available): the model planned a content task plus an "Assumptions" task, and code folds the latter into the automatic Assumptions section, leaving one task. The re-plan was never told that folding happens. **Fix (code):** a plan with too few tasks now also gets the error "Split the content into more sections; an Assumptions-only section does not count, because it is added automatically." The minimum of 2 tasks was not lowered. 101/101 tests pass; not verified live.

**Update (recording):** with about one migration run of quota left, the recording uses the original request (rehearsal 2 succeeded with it). samples/04 is back to that text.

## Fix: grounding compares facts by meaning, not spelling (code)

A live day-plan request on `gpt-oss-120b` **failed** (7 calls, 11,455 tokens, 122 s): "3 am walk 8am to 12 pm metting then from 7 game". The model wrote the meeting time as "8am-12pm" and "8am to 12pm". Grounding was a substring check, so a space before "pm" or a dash instead of "to" made a true fact "To be confirmed". The review then flagged the missing time, the repair wrote it again, grounding removed it again, and the required section stayed unresolved.

**Fix (new `app/facts.py`, used by `grounding.py`):** both the request and each checked value are turned into tokens, and times, dates and numbers get one standard form:
- times: "8am", "8 am", "8:00 a.m." → 08:00; "noon" → 12:00; "-", "till", "until" → "to";
- dates: "March 31", "31st of March", "Mar. 31", "03/31", "2027-03-31" → 31 March (a year is checked separately);
- numbers: "$40,000", "40000", "40k" → 40000;
- a bare hour after "from", "at", "by"... or starting a range ("from 7", "8 to 12pm") can be either am or pm, so "7 pm" matches "from 7". A plain count ("3 phases") is never read as a time.

An owner/due/value field is supported if every time, date, number and word in it is in the request. A record's quote must still appear as one run of the request. The old substring check runs first, so nothing that passed before fails now.

- **Still blocked:** invented times ("9am-1pm"), dates ("April 15"), years ("2026" when the request says 2027), figures ("$45,000") and surnames ("Priya Sharma" when the request says "Priya").
- **Rejected:** an LLM fact checker (a model shouldn't grade its own facts; it costs quota and isn't repeatable); a date-parsing library (a new dependency for a few formats); accepting any number 1–12 as an hour (would let "3 pm" pass from "3 phases").
- **Revises** the earlier choice of strict substring matching: format-tolerant matching proved necessary on live input, and it stays code with tests.
- **Code-verified (offline):** 132/132 tests pass, including the live day-plan case. **Not verified live.**

> **Q: Why not let the LLM decide whether "8am-12pm" matches the request?**
> A: The checker must be independent of the writer, free and repeatable. Code turns every format into one standard form and then compares exactly, so it accepts real facts written differently and still blocks invented ones.

## UI add-on: answers about Lavender itself, more greetings and goodbyes (user request, UI only)

Questions like "what can you do?", "how do I use you?" and "how were you built?" used to go to the agent, which spent one LLM call to decide they weren't document requests and then showed the off-topic reply. They are now answered in the browser from three fixed texts (who Lavender is and that Puneet made it; how to use it; the tech stack and pipeline). Greetings now also cover "how's it going", "howdy" and "namaste", and goodbyes ("bye", "good night", "see you later") get a reply.

- **Safety of the question check:** only messages of 12 words or fewer, matched against specific phrases about "you/Lavender/this/it", and never when the message contains a document word (write, create, minutes, report...). So "write minutes on how to use it" and "how do I use HubSpot" still go to the agent.
- **Rejected:** letting the LLM answer from a fact sheet (costs quota on every question and could state something wrong about the project during a demo).
- **Checked:** 26 messages in a Node script, and `node --check` passes. Not covered by pytest (browser code).

> **Q: Why fixed answers instead of the LLM?**
> A: Questions about the product have one correct answer that I control. Fixed text is instant, free and can't be wrong or changed by a prompt injection; anything outside those phrases still goes to the agent.

## Fix: a used-up daily quota says so clearly (code + UI)

When the Groq free daily quota ran out, the 429 was treated like the per-minute limit: the retry-after was hours or minutes long, the wait "would pass the deadline", tasks were skipped one by one, and the user saw a red FAILED card with a technical reason.

**Fix:**
- `GroqTransport` tells the two 429s apart: Groq's daily one says "per day" / "(TPD)" / "(RPD)". The wait comes from the `retry-after` header, or else from "try again in 14m2.5s" in the error text.
- A daily 429 raises `DailyLimitReached` at once: no waiting, no further calls. It is deliberately not an `LLMError`, so no task, review or retry swallows it; the pipeline returns HTTP 429 with "Today's free usage limit for the AI model has been used up. It resets automatically; please try again in about N minutes."
- The UI shows that message as a normal reply instead of a FAILED card.
- The per-minute 429 is unchanged (waits for retry-after, at most 3 waits).

- **Rejected:** a new `RunStatus` value (changes the API contract; HTTP 429 plus the message is enough and standard); checking quota before each run (Groq exposes only per-minute headers, not the daily balance).
- **Code-verified (offline):** 136/136 tests pass, including a mid-run daily limit (stops after 2 calls, HTTP 429, clear message) and real `groq.RateLimitError` objects for the daily and per-minute texts. **Not verified live:** the exact wording of Groq's daily 429 is matched on the text seen on 2026-10-23 ("tokens per day (TPD)").

> **Q: Why is the daily limit not handled like other LLM errors?**
> A: Other errors affect one call or one section, so the agent retries or skips. A used-up daily quota affects every call, so retrying only wastes time; stopping at once with a precise message is the honest answer.

## UI: professional tech-stack answer

"How were you built?", "tech stack", "which model" now answer with a structured reply: tech stack (FastAPI, Groq gpt-oss-120b in JSON mode, Pydantic v2, python-docx, pydantic-settings, plain JS, pytest), the request flow and the guardrails. Every line was checked against the code. It says "130+ tests" so it stays true as tests are added.

## Fix: facts dropped, unsupported paragraphs, an untrue Assumptions line and formatting (7 Dec 2026)

A live run of a library book-tracking proposal (Green Valley School, project lead Anita Rao) passed every
check but: left out "Anita Rao"; stated invented claims in paragraphs ("the library currently lacks a
digital system ... staff manually check shelves"); ended with "No planning assumptions were needed; all
content is based on the request"; repeated the heading as a bullet ("Background"); printed
"Budget: ₹40,000 — Value: ₹40,000"; and labelled risks "Proposed". All six were reproduced offline by
replaying that output through grounding, gate and rendering: 0 warnings, 0 gate failures.

**Root causes:** grounding only checked that what the document says is in the request, never the
reverse (`analysis.facts` was extracted but unused); paragraphs were never grounded, only items, and the
review's `unsupported_fact` covered names/dates/numbers, not claims about the current situation; the
Assumptions line was a constant; nothing compared an item with its heading or a value with its text;
labels were the model's choice and there was no "risk" type; nothing checked a request's own dates for
contradictions.

**Fixes (code first, prompts second):**
- Request-facts checklist (`facts.request_facts`): names (capitalised runs not starting a sentence, not
  months, not a label before a number such as "Phase 1"), numbers, dates and amounts; "eight" matches
  "8". A missing fact is added to any repair of the section sharing most words with it; if still missing,
  the request sentence is shown verbatim under "Key details from the request" with a warning.
- Paragraph grounding: a sentence with fewer than `PARAGRAPH_SUPPORT_THRESHOLD` (0.5) of its content
  words in the request, and at least 3 unsupported words, is unsupported. It is added to any repair the
  reviewer asks for; what is still unsupported is removed, listed in warnings and under "Removed" in the
  Assumptions section. A section left empty gets the "to be confirmed" note (partial), never a failure.
- Code findings never add LLM calls: they ride along with repairs the reviewer already triggers. (First
  version repaired them separately; it broke 12 existing scripted tests by adding calls, and cost quota.)
- Assumptions section built from content: assumptions, labelled suggestions per section, "To be
  confirmed" fields, removed sentences; the "nothing was added" line only when true.
- A bullet that only repeats its heading is dropped before grounding (so the section isn't "emptied").
- A value already in the item's text is hidden.
- New item type "risk"; a suggested risk (type "risk", or an untyped point in a "Risks" section) is
  always "Potential". Mitigations are "action" items and keep "Proposed".
- Minutes: discussion points and risks are records too (must quote the request) unless the user asked
  for suggestions or recommendations.
- Contradictory dates: the planner extracts dated phases (`schedule`); code checks a phase doesn't end
  before it starts or start before a phase it depends on ends, using only dates in the request. A conflict
  is shown at the top of the document, given to writer/reviewer/repair, and makes the run partial.
- Prompts: use the named person for a role; paragraphs only restate the request; risks are type "risk";
  the reviewer flags unstated claims about the current situation, problems, causes or benefits.

- **Rejected:** labelling unsupported sentences "Proposed" (a false claim about the present stays false
  with a label); failing the run on code findings (the repair limit of 3 would turn ordinary proposals into
  failed runs); a separate "Key details" section (would break "use exactly these sections").
- **Tests:** 136 → 158 (22 in `tests/test_regressions_dec2026.py`). One existing test input changed:
  the gate test's unlabelled item is now a "task", because an invented "point" in minutes is now removed
  before the gate. Test renderers take the new `notes` argument.
- **Known:** `test_required_task_skipped_for_time_fails_the_run` failed once in about 90 runs: it allows
  only a 1-second real-clock margin. It is unrelated to this change and was left as is.

> **Q: Why a word-overlap score instead of asking the LLM whether a sentence is supported?**
> A: It is deterministic, free and testable, and the threshold is one setting. It can't understand meaning,
> so it is paired with the reviewer prompt; and nothing it removes is hidden: it is listed in the document.

## Fix: code findings start repairs; goals, dates, meta text and labels (7 Dec 2026, second round)

A review of the first round's live runs found what the ride-along design left open: a code finding was
repaired only when the reviewer also flagged that section, so T1's "Anita Rao" reached the document only
through the "Key details" fallback; a stated goal came back as a "Proposed" suggestion padded with
benefits; a launch was scheduled after the end of an 8-week project; sentences described the document
("This proposal outlines…"); and N2 failed at the gate on one unlabelled suggestion the reviewer rated
minor.

**Fixes:**
- Code findings start repairs on their own, within `MAX_REPAIR_SECTIONS` (3). Reviewer-flagged sections
  take the slots first (an unrepaired material issue fails the run), then code-only ones. A code-only
  repair never fails the run: if the call fails, empties the section or the verification flags it, the
  original is kept with a warning and code's fallbacks apply (remove sentences, "Key details", labels).
  This supersedes the first round's "ride along only" choice, at the cost of up to 3 extra calls.
- Stated goals are records: the rule now says goals, objectives, scope and constraints the request states
  are records. In code, a suggestion that restates one request sentence (shares at least 3 words, at most
  1 new word) becomes a record quoting it; one that restates it but adds 2 or more new words is sent to
  repair.
- Derived end date: one start-date sentence + one duration ("8 weeks", "five working days") gives an end
  date (5 January 2027 + 8 weeks = 2 March 2027), stated to the writer, reviewer and repair. A date after
  it is sent to repair; if it remains, warning + partial. Two durations or two start dates: no end date.
- No meta text: a rule, plus a code check (patterns "this proposal outlines…", "Define the…" at the start,
  "the request", "as requested"; or 70% of a sentence's own words copied from the task purpose). Flagged
  sentences go to repair; survivors are removed with a warning. Short intros ("The phases below are
  proposed.") are allowed; "the following" and "below/above" patterns were dropped as too broad.
- A suggestion still unlabelled after repair is labelled "Proposed" with a warning; the gate stays as the
  backstop.
- Reliability: empty paragraph strings are dropped instead of failing the reply; CONTENT_RULES lists the
  exact item types from the schema; `LLM_TEMPERATURE` exists but is unset (provider default).
- Bug: `parse_date` read words starting with "d" (e.g. "date") as dates and raised ValueError on
  "Start date: 5 January 2027". Fixed by checking only the code's own date readings.

- **Rejected:** temperature 0.2 by default (try only if failed attempts stay high on 120b); failing the
  run when a code-only repair goes wrong (the fallbacks are safer than no document).
- **Tests:** 158 → 178 (19 in `tests/test_code_findings.py`, 1 gate unit test in `test_grounding.py`;
  the ride-along test was rewritten to check the repair order). Existing test texts that the new checks
  flagged were changed, never assertions: the sample summary now restates the request; the gate test uses
  placeholder text (an unlabelled suggestion is now auto-labelled); two plan-limit sections no longer
  start with "This section sets out".

## Fix: 120b live run findings: no requested items, inexact quotes, owners, labels (7 Dec 2026, third round)

The first gpt-oss-120b batch: T1 and T2 succeeded; T3 failed. The analyzer listed no requested items for
T3 (on 20b it had treated the phases as requested), so every task was optional and the completeness
check failed ("No required section kept substantive content") although sections had content. A record
"Phase 2 depends on Phase 1 being finished." was also removed, only because its quote was not one exact
run of the request. T1 showed owners "Project lead: Anita Rao", "Potential: Potential budget overruns",
"To be confirmed" owner/due on the budget figure and a risk, and lowercase item text in T2.

**Fixes:**
- Completeness: when no section was required, the run succeeds if at least one section keeps content.
  A date conflict still makes the run partial with the note at the top (tested together).
- Quotes: a record's quote or text is also supported when all its content words appear in the same
  order within one clause of one request sentence (clauses end at , ; : and "but"), with the same
  negations. Reordered words, an added or dropped "not"/"no", and words joined across sentences fail.
- Owners: proposals (T1's timeline steps and mitigations) carry their owner inside the labelled
  suggestion ("Proposed" in the Basis column or before the bullet), so they are never records. A record's
  owner must be named in the request sentence the record comes from; otherwise it shows as
  "Name (Proposed)" with a warning. The role prefix is removed ("Project lead: Anita Rao" → "Anita Rao").
- Fields that don't apply (owner/due on a figure or risk, owner/value on a decision, all three on an
  attendee) are left empty instead of "To be confirmed", unless the request states them.
- Rendering: a leading repeat of the label is dropped; the first letter is capitalised unless the first
  word is mixed case ("iPhone").

- **Rejected:** "To be confirmed" for unassigned record owners in minutes (the instruction is that
  unassigned owners show as Proposed, so the reader sees it is a suggestion); fixing owners in the
  prompt only (the model's format varies by run, so code normalises it).
- **Tests:** 178 → 189 (11 in `tests/test_regressions_120b.py`).

## Redesign, phase 1: realistic pacing and visible waiting time (8 Dec 2026)

Runs spent most of their time waiting. The pacer booked the estimated prompt (characters / 3, +20%,
about 1.6x the real count) plus the full completion cap, so T1's analyze call booked 6,100 of the
7,500-token window for about 3,300 real tokens, and a run made about one call per minute.

**Changes:**
- Estimate: characters / 4 + 10% (T1 analyze: 2,481 estimated vs about 2,300 real).
- The pacer books the prompt plus half the completion cap (`COMPLETION_RESERVE_SHARE`), then settles to
  the provider's real usage, as before. T1 analyze now books 3,731 of 8,000.
- The per-call cap and token ceiling still use the worst case (full completion cap), so no call larger
  than the cap is ever sent.
- Window = the real TPM, 8,000 (Groq docs list 8K TPM for gpt-oss-120b and 20b).
- Prompt caching: Groq caches exact prompt prefixes automatically for gpt-oss models, and cached tokens
  don't count toward rate limits. The client reads `cached_tokens`, settles the pacer without them, and
  logs Groq's per-minute token headers.
- Usage report: `wait_s` (time waiting for the rate limit: pacing plus 429 retry-after) and
  `cached_tokens`, also shown in the UI.

- **Rejected:** pacing on Groq's `x-ratelimit-remaining-tokens` header for now. The headers are logged;
  one live run will show whether Groq counts `max_completion_tokens` against TPM before we rely on them.
- **Tests:** 189 → 195 (6 new in `test_llm.py`: estimate, half-cap booking, worst-case cap, wait time,
  cached tokens, header parsing). One test double (`_RecordingCompletions`) now mimics the SDK's
  raw-response call; no assertion changed.
- **Offline vs live:** tests prove the arithmetic and accounting. Only a live run shows the real speed-up
  and whether a 429 appears when usage beats the booking (it is then retried after Groq's wait time).

> **Q: Why not book the full completion cap to be safe?**
> A: The cap is a ceiling, not the usual size. Booking it made every run wait for tokens it never used.
> Settling to real usage keeps the window accurate, and a rare 429 is handled by retry-after.
## Redesign, phases 2–4: three calls, hard vs advisory checks, one style guide (8 Dec 2026)

Before: analyze, one call per section, a chunked review, up to 3 repair calls and a verification review,
often 8–12 calls and 3–6 minutes. Code rules also deleted text, which hid real problems and sometimes
removed good content.

### Phase 2: three LLM calls

**Flow:** screen (code) → **analyze** (outline + schedule) → **draft** (every section in one reply) →
code checks → **review and revise** (one call; returns only the changed sections and a change list) →
formatting cleanups, hard fact rule, completeness, key details (code) → render.

- Analyze runs at temperature 0.2 with a fixed seed so the outline is stable. Code checks the outline
  (section count, every requested item covered) and sends problems back once; an item still uncovered
  gets its own section. `required` is set in code from `covers`.
- Draft is split into two calls only if one reply would not fit the per-call cap.
- Revise always runs once. It gets the draft and the code notes, and checks what code cannot: every
  record is stated in the request, no duplication, no request text restated as a suggestion, content
  under the right heading, correct labels. Code merges the changed sections back in.
- The run fails only for: not a document request, input rejected, a provider/quota error, or a requested
  item still missing after review. A review that cannot run keeps the draft and makes the run partial.
- **Removed:** `app/agent/executor.py` and `app/tools.py` (per-section tools), dependency ordering, the
  re-plan and merge-to-limit code, chunked review, the repair loop and verification review, and the
  "gate" before rendering.

> **Interview notes (phase 2)**
> **Q: Why one draft call instead of one per section?** Each section call resent the request and
> instructions and waited for the rate limit; one call sees the whole outline, so sections don't repeat
> each other, and a run fits in about 15K tokens.
> **Q: Why return only changed sections from review?** It roughly halves the review's output tokens on a
> good draft, and an empty change list is a clear signal the draft was fine.

### Phase 3: hard checks vs advisory notes

- **Hard (enforced in code):** schema validation with one retry; input screening; every requested item
  covered; a name, number, amount or date found in neither the request nor a code-derived fact (e.g. an end
  date from a start date and a duration), on unlabelled content, is **labelled "Proposed" or marked "to be
  confirmed"**, never deleted and never a failure. A date the request states is never an error.
- **Advisory (notes sent to the review call, never delete content or fail the run):** weak word overlap
  with the request, sentences about the document itself, labelled items that restate the request,
  unlabelled suggestions, late dates, duplicates across sections, placeholders, request facts missing
  from the draft.
- **Removed:** `source_quote` and its quote matching (replaced by the name/number/date rule; your choice),
  automatic sentence removal, automatic duplicate removal, the auto "Proposed" label on unlabelled
  suggestions, the forced "Potential" label on risks, the owner "(Proposed)" rule, and the "not
  applicable" field rule (now a formatting cleanup).
- **Still respected:** your earlier rejection of auto-removing text that repeats the request. It is only
  a note to the reviewer.

> **Interview notes (phase 3)**
> **Q: Why not delete invented content?** Deleting hid the problem from the reader and sometimes removed
> good sentences. Labelling keeps the content and tells the reader exactly what to confirm.
> **Q: Isn't advisory weaker?** For facts that matter (names, numbers, dates) the rule is still hard.
> Meaning-level problems go to the model, which can judge meaning; code word-overlap could not.

### Phase 4: one style guide, one example, slimmer schema

- One system prompt: 9 style rules plus one compact worked example (an office move). Every call starts
  with the same system prompt and request, so Groq can cache that prefix; step instructions and the JSON
  schema come last.
- Item schema: `kind`/`type` and `assumption_id` removed; owner/due/value only on table rows; labels only
  in the `label` field (a label typed into the text is moved there; an unknown label becomes "Proposed").
- Draft and revision models ignore extra fields instead of retrying the call.

> **Interview notes (phase 4)**
> **Q: Why a worked example instead of more rules?** Ten rules plus one example showed the model the
> format and labels at once; the earlier 30+ rules contradicted each other and cost tokens on every call.

### Tests: 195 → 164 cases (offline, FakeLLM)

- **New:** `test_planner.py` (8: outline retry, leftover sections, required from covers, Assumptions
  folding, temperature and seed); `test_llm.py` +3 (check feedback, sampling, schema last).
- **Rewritten to the new design:** `test_pipeline.py` (three calls, shared prefix, whole-outline draft,
  revise merges only changed sections, failed review → partial), `test_grounding.py` (label or mark, never
  delete), `test_code_findings.py` and `test_duplicates.py` (now notes, nothing removed),
  `test_plan_limits.py` (every call fits; draft split; revise shrinks or skips), `test_completeness.py`,
  and both live-regression files (same failures, now checked as "noted to the reviser, then labelled or
  shown", not "removed").
- **Retired with the code they tested:** plan validation, dependency cycles and merge-to-limit
  (`test_guardrails.py`, `test_plan_limits.py`), chunked review, repair and verification
  (`test_pipeline.py`), quote matching (`test_facts.py`, `test_regressions_120b.py`), the gate and
  `assumption_id` (`test_grounding.py`), forced risk labels and sentence/duplicate removal. Each live
  failure they replayed still has a test in the new form.
- **Offline vs live:** offline tests prove the flow, call count, token arithmetic, merging and the hard
  rule. Only live runs show the speed, whether caching applies, and whether the model fixes what the
  notes point out.

## Redesign, phase 4b: the .docx reads like a professional's document (8 Dec 2026)

The document still carried agent and audit text: a label legend, "Proposed:" / "Potential:" before
bullets, a "Basis" table column, "Added beyond the request" counts, a "Not stated in the request" list, a
"Key details from the request" block, and a "Generated by…" footer. A reader would not write any of that.

**Changes:**
- **Renderer:** none of the above is printed. Labels stay in the data for the code checks. A table cell
  whose field doesn't apply is empty; a field still to be confirmed shows "TBC". Assumptions are plain
  sentences, and their section appears only when there are any. One **Open Questions** list at the end
  collects date conflicts in the request ("... Please confirm the dates."), the analysis's questions for
  the user (`missing_info.detail`, now asked as a question), and TBC fields ("Who will own “X”?"). If the
  model wrote its own Open Questions section, code adds to it instead of making a second one.
- **Footer:** `DOCUMENT_FOOTER` setting, off by default.
- **Findings move to the API warnings and result card:** request facts the document never mentions
  ("'Anita Rao' from the request is not in the document.") and every hard-rule fix.
- **Hard rule, made visible without labels:** an unstated name/number/date in an unlabelled bullet or row
  is now also marked "(to be confirmed)" in the text, as paragraphs already were, because the "Proposed"
  label is no longer printed. A value field is checked only for unstated facts, so a descriptive value
  (a mitigation) is kept.
- **Prompts:** the style guide (10 rules) says labels aren't printed, so suggestions must read as
  suggestions ("We recommend…", "Proposed Timeline"); risks go in a Risk / Mitigation table; don't write
  open questions. The worked example shows this. The analyze step lists the standard structure per type
  (minutes, proposal, plan) and asks for "Proposed …" headings over suggested content.
- **Wording fixes:** the derived end date now reads "Schedule nothing after {end} unless the request
  itself states a later date." (matches the late-date note). The revise step says a short introductory or
  linking sentence with no new facts is fine even if a note flags it; notes must not make writing stiff.

- **Cost:** the system prompt grew from 2,310 to 3,104 characters (about +220 tokens per call). Estimated
  prompts for T1: analyze about 2,600, draft about 2,200, revise about 2,800 tokens.
- **Tests: 164 → 167.** Changed: the docx test now asserts no label words, no Basis column, no legend or
  footer, plain assumptions and Open Questions (+2 new: a drafted Open Questions section is reused; no
  empty Assumptions/Open Questions sections). In the regression files, the "Key details", "Assumptions
  lists what was added", "nothing added says so" and "labels render before each suggestion" tests became:
  missing facts are a warning, no audit text in the document, the footer is a setting, TBC fields become
  Open Questions, suggestions render without label words. Hard-rule tests now expect the inline mark (+1:
  a descriptive value is kept). Conflicts are asserted under Open Questions instead of at the top.
- **Offline vs live:** tests prove what the renderer prints and what code moves to warnings. Only live
  runs show whether the model words suggestions naturally and follows the standard structure.

> **Interview notes (phase 4b)**
> **Q: If labels aren't printed, how does a reader tell a suggestion from a fact?** The same way as in any
> professional document: by headings ("Proposed Timeline") and wording ("We recommend…"). Where code
> found an unstated fact, it is marked "(to be confirmed)" in the text, so honesty no longer depends on a
> label the reader would never see.
> **Q: Why move the audit text to warnings?** The document is the user's deliverable; how it was checked is
> for the user, in the result card, not for the reader of the document.

## Live T1 (8 Dec 2026): draft reply was not an object; strict structured outputs and header pacing

**What happened:** the first live run of the redesign (T1, gpt-oss-120b) failed at the draft step. Both
attempts returned valid JSON that was not an object ("root: Input should be an object"), most likely the
sections list without its `{"sections": ...}` wrapper. JSON mode only checks syntax. 3 calls, 7,285 tokens,
62 s, of which 56 s was waiting. The run stopped there, as agreed.

**What the run showed:**
- Groq's headers matched real usage (after analyze: 5,503 of 8,000 left), so `max_completion_tokens` is
  not charged up front.
- Groq refills its per-minute bucket continuously (about 133 tokens/s): the header said 3,504 available,
  enough for the retry after about 5 s, but the sliding window waited 56 s for a whole minute to pass.
- 0 cached tokens: prompt caching did not apply (not pursued; still reported).

**Changes:**
- **Strict structured outputs** for analyze, draft and revise: `response_format` `{"type": "json_schema",
  "json_schema": {"name", "strict": true, "schema"}}` (Groq lists gpt-oss-120b and 20b for strict mode).
  `strict_json_schema()` derives the wire schema from the Pydantic models: every property required,
  optional fields nullable, `additionalProperties: false`, only the keywords Groq documents (`pattern`,
  `minLength`, defaults are dropped and still enforced by Pydantic). The Pydantic models are unchanged, so
  code that builds them keeps its defaults.
- **Schema text removed from the prompt** (constrained decoding enforces it). The estimate still counts
  the schema, since the provider most likely gives it to the model as prompt tokens; the next live run
  shows the real number.
- **One retry kept** (Groq may still return an error such as `json_validate_failed`).
- **Rejected replies are logged** with their first 300 characters, so a failure shows its cause.
- **Pacing on Groq's headers:** `x-ratelimit-remaining-tokens` and `x-ratelimit-reset-tokens` give the
  bucket and its refill rate; the wait is the shortfall at that rate (+0.25 s), counting tokens booked
  since the headers were read. Headers older than the window, or missing, fall back to the sliding window.
  A 429 still waits for retry-after.
- **Rejected:** unwrapping a bare list or a quoted string in code (your decision: fix it at the source).

- **Tests: 167 → 185.** Changed: the "schema goes last" test became "schema sent as a strict response
  format, not prompt text"; the half-cap booking test now counts the schema in the prompt estimate.
  New: strict schemas follow Groq's rules (3 models); strict-shaped replies with every field and nulls
  validate; the transport sends `json_schema` with `strict: true`; a rejected reply is logged (first 300
  characters); reset times in every Groq format (7 cases); header pacing: T1's numbers give about 5 s,
  no wait when there is room, later bookings count, stale/incomplete headers fall back, and the client
  paces on the previous reply's headers. `FakeClock.advance` added for time passing without a wait.
- **Offline vs live:** tests prove the request format, the schema rules and the wait arithmetic. Only a
  live run shows that Groq accepts the schemas, how it counts their tokens, and the real waits.

> **Interview notes (live T1 fixes)**
> **Q: Why strict mode instead of tolerant parsing?** Constrained decoding makes a wrong shape impossible
> at the source; tolerant parsing would hide a format problem and grow special cases.
> **Q: Why trust the provider's headers over our own pacer?** They are the provider's actual state. Our
> sliding window assumed tokens come back only after a full minute; Groq refills them continuously, so
> the headers turned a 56 s wait into about 5 s. Our window stays as the fallback.

## Live T1, second run: facts, visible suggestions and the title (8 Dec 2026)

The second T1 run succeeded (3 calls, 8,016 tokens, 13.9 s of which 7.9 s waiting; Groq accepted the
strict schemas; 768 tokens cached on the review call) but showed three content problems.

**1. Request facts left out ("3 volunteers"; Anita Rao only as a task owner, not as project lead).**
Root cause: the analysis extracts `facts`, but the brief sent to draft and revise never included them.
- The brief now has `facts`. The draft step says every fact must appear, people with their roles (example
  from the worked example, "Dana Lee, the Facilities lead", not T1's own data). The review checks it.
- The code check missed it because "3" matched the "3" in "Weeks 3-5". A stated number is now matched
  with the noun it counts ("3 volunteers", "8 weeks"): the noun must follow the number (one word may be
  between). A number after a label ("Phase 1 runs") or a year keeps the old matching.

**2. An invented budget split read like fact.** The rows were labelled as suggestions, but labels are not
printed and the heading was the user's "Budget".
- Model first: style rule 4 and the worked example now open a table or list of suggested rows with a
  short line saying so ("We propose the following schedule, ..."); the review checks it; a code note tells
  the reviewer when a section lacks it.
- Code fallback (`introduce_suggestions`, after the review, before the hard rule): if a section's
  Proposed/Recommended/Illustrative rows state a figure, date or name the request doesn't, and neither the
  heading nor any paragraph says propose/recommend/suggest/estimate, one line is added: "Proposed budget,
  for approval:" (Illustrative only: "Illustrative figures, for discussion:"). The heading is never
  renamed. "Potential" risks are excluded: they already read as possibilities. A warning reports it.

**3. Generic title ("Project Proposal").** The analyze step now says the title names the subject, with a
neutral example ("Head Office Move Plan", not "Project Plan").

- **Tests: 185 → 192.** Changed: the T1 checklist now expects "3 volunteers" and "8 weeks". New: a number
  is mentioned only with its noun ("Weeks 3-5" isn't "3 volunteers"; "three volunteers" and "3 student
  volunteers" are); a label number gets no noun; facts reach the draft and review prompts; the intro line
  is added with the heading kept; no intro when one exists, for Potential risks, or for stated figures;
  Illustrative wording; the reviewer gets the note first and the document shows the intro.
- **Cost:** about +60 to +120 prompt tokens per call (T1 bookings: 3,889 / 4,330 / about 4,450).
- **Offline vs live:** tests prove the brief, the checker and the fallback. Only a live run shows whether
  the model now states the facts and introduces suggestions itself.

> **Interview notes (T1 second run)**
> **Q: Why not just rename the heading to "Proposed Budget"?** The user chose the section names; renaming
> them breaks the request. An intro line says the same thing in the way a professional document would.
> **Q: Why did the fact check miss "3 volunteers"?** It checked each number on its own anywhere in the
> text. A number only means something with what it counts, so it now has to appear with its noun.

## 2026-12-08 · Live T1, third run, and three fixes

The third T1 run succeeded and the content fixes worked: the title names the subject, Background says
"Anita Rao, the project lead … a team of three volunteers", and the model wrote the intro lines itself
("We propose the following timeline:"). It took 4 calls, 13,551 tokens and 67.7 s, 57.5 s of it waiting.

**1. A provider error caused a one-minute wait.** Groq rejected draft attempt 1 with `json_validate_failed`
even in strict mode (the one retry worked). We neither logged the error body nor read the error reply's
rate-limit headers, and the failed booking (4,362, real usage unknown) plus the retry was more than the
8,000 bucket, so the pacer fell back to a full 60 s window.
- The error's body (first 300 characters, which hold Groq's `failed_generation`) is logged.
- The error reply's rate-limit headers go to the pacer, like a normal reply's.
- When the need is more than the bucket holds, the wait is until Groq's reported reset, not a window.
- Still one retry; nothing else for this intermittent failure.

**2. A wrong date in Assumptions** ("ends 23 February 2027"; it is 2 March 2027). The analyze call
calculated the end date itself, and assumptions went to the document without any check. Fixed at the
cause, with no code that deletes assumptions:
- The analyze step now gets the same derived-date block as draft and review, so it never calculates it.
- The analyze prompt: an assumption is a planning choice where the request is silent, never a date or
  figure computed from the request; a computed end date belongs in the timeline.
- Assumptions now go through the same checks as sections: a code note flags an unstated date or figure;
  review check 6 covers them and may return a corrected list (`assumptions`, null if unchanged); after the
  review, the hard fact rule marks any unstated name, number or date "(to be confirmed)" (the derived end
  date counts as stated). If the user asked for assumptions, a review that removes them all is ignored.

**3. An intro line before the wrong paragraph.** The renderer printed every paragraph before the table.
A paragraph ending with a colon is now printed last, directly before the section's list or table.

Accepted as minor: slightly loose week dates in the suggested timeline.

- **Tests: 192 → 202**, none changed. New: a Groq JSON error keeps its body snippet and headers; the error
  is logged and the retry paces on its headers; a need above the bucket waits for the reset; the analyze
  prompt has the derived date and the assumption rule; a wrong assumption date is noted and the review's
  correction is used; a kept one is marked, not deleted; the derived end date counts as stated; the review
  can't remove requested assumptions; colon paragraphs print before their table, and keep their place
  without one.
- **Cost:** T1 bookings about 3,973 / 4,330 / 4,654 (+84 analyze, +200 revise).
- **Offline vs live:** tests prove the logging, the pacing arithmetic, the prompts, the checks and the
  render order. Only a live run shows whether the model now leaves dates out of assumptions and whether
  Groq sends rate-limit headers on a 400.

> **Interview notes (T1 third run)**
> **Q: Why not just delete a wrong assumption in code?** Code can't tell a wrong planning choice from a
> right one; it can only see that a date or figure isn't in the request. So it gives the model the right
> date up front, asks the review to correct it, and as a last resort marks it "(to be confirmed)", like
> any other unstated fact, so nothing is silently lost.
> **Q: Why did one failed call cost a minute?** The pacer didn't know what the failed call really used, so
> it assumed the worst and waited out a full window. Groq's own headers on the error reply say how full the
> bucket is, so the pacer now reads those and waits only for the refill.

## 2026-12-08 · Live T1, fourth run (after the three fixes)

Success: 3 calls, no failed attempts, 8,766 tokens (0 cached), 18.8 s, of which 11.9 s waiting (header
pacing before the review). All request facts are in the document (Anita Rao leading, three volunteers,
5 January 2027, ₹40,000, the goal); the timeline ends on 2 March 2027, the correct derived date; the
suggested budget split adds up to ₹40,000 and opens with "We propose the following budget breakdown:",
printed directly before its table. The analysis made no assumptions this time, so there is no Assumptions
section and no wrong date. No warnings; 0 facts marked to be confirmed.
- Not exercised: the provider-error path (no call failed) and the assumption checks (none to check);
  both are covered only by offline tests so far.
- Minor: Goals is one sentence; timeline owners are "Volunteer 1/2/3"; budget rows all name Anita Rao.

## 2026-12-08 · Phase 5 live runs: T3 partial (expected), N1 failed (stopped)

- **T3:** partial, as designed: the request's dates contradict each other. 4 calls (analyze attempt 1
  rejected: outline covers were not R ids; the retry worked), 9,940 tokens, 31.8 s (24.8 s waiting).
  The conflict appears under Open Questions and also as a bullet in Overview (said twice). No invented or
  missing facts.
- **N1 (meeting minutes): failed.** 3 calls, 7,880 tokens (3,328 cached), 45.8 s (37.3 s waiting; the
  bucket was nearly empty after T3). "Requested item R2 ('Summary') is still missing after review: 'Summary'
  is empty." The review returned S2 among its changed sections, and code replaced the draft's Summary
  with it, so most likely the review returned Summary empty (probably to avoid repeating the decisions).
  The replies weren't logged, so this is not confirmed. N2, N3 and S04 were not run.

## 2026-12-08 · Fixes after the N1 failure

1. **Merge guard.** A section the review returns with no content keeps its drafted version, with a
   warning ("The review returned 'Summary' empty; the drafted version was kept."). A review never empties
   a section. If the draft itself was empty, the completeness check still fails the run, as it should.
2. **Revise prompt.** Check 2 adds: "Never empty or remove a requested section; a summary may briefly
   restate the key decisions."
3. **Repetition note removed.** The note '"…" is also in section X; say it once' was a blunt word match:
   it can't tell a summary that restates the decisions from real repetition, and it most likely pushed
   the review to empty Summary. The review's own checklist already covers repetition.
4. **Logging.** Each code note is written to the app log ("Code note for S2: …"), next to the review's
   change list ("Revise: …"), so the cause of a failure like N1's is visible. The live script shows both.
5. **T3 conflict said twice.** Code already lists request conflicts under Open Questions, so the
   conflict block now tells the draft and review steps not to state it in any section; the dates are
   still copied exactly, never reconciled.

- **Tests: 202 → 204.** Changed: the two repetition-note tests are now one test that expects no note
  (and nothing removed); the T3 conflict test also checks the new wording. New: a section returned
  empty keeps its draft (with the warning and the logged change list); the review is told never to empty a
  requested section; code notes reach the app log.
- **Offline vs live:** tests prove the guard, the prompts and the logging. Only a live run shows whether
  the model now keeps Summary and leaves the conflict to Open Questions.

> **Interview notes (N1 failure)**
> **Q: Why did a correct-looking review fail the run?** The review replaced Summary with an empty section,
> and code trusted it. Now code treats an empty replacement as no change: the model can improve a
> section, never delete it.
> **Q: Why remove a check instead of improving it?** It gave the model a wrong instruction in a case it
> couldn't recognise, and the model's own review already covers repetition. A hint that misleads is worse
> than no hint.

## 2026-12-08 · Phase 5 live runs after the N1 fixes: N1, N2, N3, S04 all succeed

| Run | Status | Calls | Tokens (cached) | Time (waiting) |
|---|---|---|---|---|
| N1 minutes | success | 3 | 7,752 (0) | 14.5 s (9.6 s) |
| N2 feedback pilot | success | 3 | 8,039 (768) | 50.2 s (44.3 s) |
| N3 sales minutes | success | 3 | 7,611 (0) | 46.6 s (41.1 s) |
| S04 migration plan | success | 4 (1 failed) | 11,520 (2,816) | 72.7 s (63.3 s) |

None was over 120 s. Most of the waiting came from running back to back: each run started with Groq's
per-minute bucket nearly empty from the one before (23 to 1,192 tokens left).
- N1: Summary kept; all facts present. Summary is thin ("discussed the product roadmap and upcoming
  releases").
- N2: the action plan's suggested roles are missing (every owner TBC, then one Open Question asks who owns
  all six steps): the model read "Do not invent assigned people" as "no roles". The two assumptions
  are also stated in Proposed Approach (said twice), and "e.g., Google Forms (to be confirmed)" reads oddly.
- N3: clean; all facts present, no invented facts.
- S04: the timeline conflict is handled (a 4-week phased plan), the owners are roles, and invented week
  ranges are marked "(to be confirmed)". Analyze attempt 1 was rejected: missing_info item_id values were not
  R ids (T3 had the same with outline covers). The storage tool and document count appear three times:
  Overview, Management Decisions and Open Questions.

## 2026-12-08 · Fixes for N2 and S04 (repetition, clutter, roles, ids)

**1. Repetition.** Open Questions repeated S04's requested "Management Decisions", and N2 restated its
assumptions in the approach. The review couldn't see either: Assumptions and Open Questions were added by
the renderer after it. Now code builds both sections right after the draft (Assumptions from the
analysis; Open Questions from the request's conflicts and missing_info). They go into the review's input
as ordinary sections at the end, and the review removes repeats: check 6 says to say each thing once. Code
never re-adds what the review removed. After the review, code adds only new questions, for table fields
left "To be confirmed" (the review never saw those). The review may empty these two sections (then they
are left out, without a warning), unless the user asked for assumptions. The separate
`Revision.assumptions` field from the T1 fix is gone: the review edits the Assumptions section like any
other, and the hard fact rule covers it as a section. Open questions are never fact-marked.

**2. Clutter.** In S04, code marked nothing ("0 facts marked"): the model wrote "(to be confirmed)" in
the Timeline cells itself, probably because the request says "Do not invent confirmed dates". In N2,
code marked "Google Forms" in an assumption. Fixes:
- Style rule 9: a suggestion is already unconfirmed; never add "(to be confirmed)" to it.
- Formatting cleanup: in a section whose heading or intro presents its rows as a proposal, a "(to be
  confirmed)" on a row labelled as a suggestion is removed. Unlabelled rows and plain sentences are still
  marked by the hard rule.

**3. N2 roles.** The analysis isn't in the log, but the document shows the cause. Every missing_info
detail is printed as an Open Question, and N2's only one was the code's "Who will own…?" for TBC owners. So
missing_info was empty, the hard rule changed no owner (no warning), and the draft wrote "TBC" itself:
style rule 9 ("To be confirmed for an owner … the request doesn't give") overrode rule 8 (suggest a
role), helped by "Do not invent assigned people". Fixed in the prompts, with no code rule:
- Rule 8: only named people may not be invented; a suggested role ("Survey lead") is a labelled
  suggestion; when the request asks for suggested roles or names no owner, suggest a role.
- Rule 9: "To be confirmed" only for a fact only the user can give (a named person, a date, an amount).
- Analyze point 5: a suggested role or a risk is a suggestion, not missing info.
- Review check 2: requested suggested roles are roles, not "To be confirmed".
- The analysis (requested items, missing_info, assumption count) is now written to the app log.

**4. Analyze ids.** The analyze prompt says covers and missing_info item_id use the requested_items ids
exactly (R1, R2, …), never a name. The id check moved from schema validation to the planner's outline
check, so the retry feedback lists the valid ids ("Phases, storage tool are not (the only valid ids are R1,
R2)"). If a wrong id is still there after the one retry, it is dropped from the plan, and the run doesn't
fail.

- **Tests: 204 → 217.** Changed:
  - Three expect the code-built Assumptions section after the planned sections.
  - Two assumption tests now use the Assumptions section (the review edits it; one emptied by the review
    is kept when requested).
  - The schema-validation id test is now a planner feedback test.
- New (`test_regressions_phase5.py`):
  - The review input shows both closing sections.
  - A removed question stays removed; all can be removed without making the run partial.
  - A later TBC field still becomes a question.
  - Clutter is removed only on labelled rows in a proposal section; questions are never marked.
  - The role prompts; the analysis log.
  - Id feedback with valid ids, or "leave them empty"; a leftover wrong id is dropped.
- **Cost:** bookings about 4,123 / 4,399 / 4,824 (worst case 6,399, under the 7,500 cap).
- **Offline vs live:** tests prove the flow, the guard and the cleanups. Only live runs show whether the
  model removes the repeats, writes roles and uses the right ids.

> **Interview notes (N2/S04)**
> **Q: Why build Assumptions and Open Questions before the review?** A reviewer can only remove a repeat it
> can see. Adding those sections after the review meant no one ever checked them against the rest.
> **Q: Why didn't you add a code rule to fill in roles?** Code can't write a sensible role; the model can.
> The cause was two prompt rules pulling in opposite directions, so the fix is in the prompts.

## 2026-12-08 · Live N2 (success) and S04 (failed at analyze)

- **N2:** success. 3 calls, 8,462 tokens, 19.3 s (13.3 s waiting). The analysis had no missing_info (now
  logged). Each action-plan row has a suggested role (Project lead, Survey coordinator, Customer outreach
  team, Data analyst). The assumptions appear once, in Assumptions; no "(to be confirmed)" clutter; no
  warnings. Weak spot: the review cut the approach statements from Summary after the "mostly not in the
  request" code note, so the requested "practical approach" is thin: Summary only restates the
  constraints, and the action plan carries the approach.
- **S04:** failed, 65 s after N2. 2 calls, 5,918 tokens, 4.8 s. Both analyze attempts returned
  `"title": null`, and the retry feedback ("document requests must set: title") didn't change that. The
  strict schema allows null for title (it is nullable for non-document requests), so constrained
  decoding never forces a title. Not yet fixed.

## 2026-12-08 · Fixes: required title, support note only for records

1. **Title.** `title` and `document_type` are now plain strings, empty only for a request that isn't
   for a document. With strict outputs, every property is required and these are no longer nullable, so
   constrained decoding makes the model write them (S04 returned `"title": null` twice). The validator
   still rejects an empty title for a document request. The API reports no title for a refused request.
2. **Support note only for record documents.** The "… is mostly not in the request; keep only stated
   facts" note now goes only to record documents (minutes, reports of what happened), where every
   sentence must be supported. A plan or proposal is expected to add approach content: in N2 the note
   made the review cut the requested practical approach. Invented names, numbers and dates are still
   caught by the hard rule in every document.

- **Tests: 217 → 220.** Changed: three tests of the note's mechanics now use a record document; the T1
  pipeline test now checks that a proposal gets no support note (the review's own fix is still used).
  New: a proposal gets no note for approach content while a record does; title and document_type are
  required non-null strings in the strict schema; a refused request reports no title.
- **Offline vs live:** tests prove the schema and which notes are sent. Only a live run shows that the
  model now always writes a title and keeps the approach.

> **Interview notes (title, support note)**
> **Q: Why did retry feedback not fix the missing title?** Strict mode only lets the model write what the
> schema allows, and null was allowed. Making the field a non-null string fixes it at the source; the
> feedback can't override the schema.
> **Q: Why switch off a safety check for plans?** It measured word overlap with the request, which is right
> for minutes but wrong for a plan, whose job is to add an approach. The fact checks that matter (names,
> numbers, dates) still run on everything.

## 2026-12-08 · Live S04 and N2 after the title and note fixes: both succeed

| Run | Status | Calls | Tokens (cached) | Time (waiting) |
|---|---|---|---|---|
| S04 migration plan | success | 3 | 8,871 (1,280) | 21.3 s (15.1 s) |
| N2 feedback pilot (65 s later) | success | 3 | 8,456 (512) | 23.3 s (15.9 s) |

- **S04:**
  - The title is set on the first try and the ids are R ids.
  - Owners are roles; no "(to be confirmed)" clutter.
  - The decisions are listed once (missing_info was empty, so there is no Open Questions section).
  - Problem: the plan says the parallel work meets both the two-week target and the three-week review
    "without extending the overall schedule", and it schedules the migration in Week 2 while the access
    review runs to Week 3. The timeline conflict isn't resolved; the plan papers over it.
- **N2:**
  - Every action row has a role.
  - The review removed the "Google Forms / SurveyMonkey" examples from Assumptions after the
    assumption note; no support note was sent.
  - Still thin on approach: the analysis made the requested items "First/Second/Third section of the
    proposal" (from "Group the content into three sections") instead of approach, action plan and risks.
    So there is no approach section, and the completeness check can't see that the approach is missing.
  - Minor: "(e.g., Google Forms)" in a row; "offer a brief incentive" sits uneasily with no budget; the
    assumptions overlap the first two action rows.

## 2026-12-08 · Prompt fixes for S04/N2 content, and per-call reasoning effort

1. **S04: the timeline conflict was papered over.** Analyze point 3: when the request's constraints
   conflict, one requested item is an honest resolution (extend the timeline, or name what has to give).
   Review check 5: a schedule never puts a step before something it depends on has finished, and never
   claims a conflict is solved when it isn't.
2. **N2: the requested items were "First/Second/Third section".** Analyze point 3: "Group the content
   into three sections" is a layout instruction, not three items; each thing the request asks to include
   (an approach, an action plan, risks) is an item.
3. **Reasoning effort per call.** It's now a sampling setting per call: analyze uses
   `GROQ_REASONING_EFFORT` (low); draft and review use `REASONING_EFFORT_DRAFT` / `REASONING_EFFORT_REVISE`,
   both "medium" by default. It's a model-quality lever instead of more rules; there is time headroom
   (about 22 s against 120 s). Reasoning tokens (Groq's `completion_tokens_details.reasoning_tokens`, if
   reported) are logged per call with the effort used, and summed per request. Note: reasoning tokens count
   toward each call's completion cap and the per-minute limit.

- **Tests: 220 → 224.** Changed: the analyze sampling test now also expects reasoning "low", and draft and
  review "medium". New: the transport sends the call's effort and reads reasoning tokens; reasoning tokens
  are counted and logged; the analyze prompt treats a section count as layout and a conflict as an item; the
  review prompt has the dependency and unsolved-conflict check.
- **Offline vs live:** tests prove the settings reach Groq and the prompts. Only a live run shows the cost
  of "medium" and whether it helps.

## 2026-12-08 · Live S04 with medium reasoning: partial (review failed), N2 not run

S04: partial. 4 calls (2 failed), 16,841 tokens (768 cached), 60.6 s (41.5 s waiting): over both limits
set for this trial (60 s, 15K tokens).
- Analyze (low, 279 reasoning tokens): the requested items are now real items, and missing_info
  is filled.
- Draft (medium, 815 reasoning tokens, 3.2 s): fine. The conflict is now handled honestly ("aligned to the
  longer three-week access review"; management must accept the longer duration).
- Review (medium): Groq rejected both attempts with `json_validate_failed`, even in strict mode ("additional
  property" in an item; a section written as a string). The new error-body log showed the cause. Groq sent
  rate-limit headers on the 400s, so the retry was paced on them (27.4 s, not a full minute). The draft was
  kept, so its repeats were never reviewed: Management Decisions and Open Questions both list the storage
  tool and the document count. "Accept the three-week project duration" also disagrees with the
  Weeks 3–4 migration row.
- Reasoning tokens on the failed attempts are not reported (each was charged its full 5,138 booking).
- Stopped here, so N2 was not run. Recommendation: revert draft and review to "low" (the trial's rule);
  keep the prompt fixes, which worked.

## 2026-12-08 · Reasoning effort: draft medium, review low

The middle ground, as agreed. The draft stays "medium" (fine in the trial: 815 reasoning tokens,
3.2 s); the review goes back to "low" (`REASONING_EFFORT_REVISE` default), because both medium review
replies were rejected as invalid JSON. The prompt fixes stay. Tests: 224, one changed (the review's
sampling now expects "low").

## 2026-12-08 · Live S04, draft medium + review low: partial again (review JSON rejected)

S04: partial. 4 calls (2 failed), 16,916 tokens (768 cached), 51.2 s (40.8 s waiting). Analyze (low, 188
reasoning tokens) and draft (medium, 1,081 reasoning tokens, 3.7 s) were fine. The review was rejected
by Groq twice at **low** effort as well, so reasoning effort is not the cause.

Cause, from the four logged error bodies (two runs):
- Every rejection was a reply that leaves out keys the strict schema requires (`items`; the unused
  column labels), adds a key, or writes a section as a string.
- So Groq checks the reply against the schema after it is generated, but doesn't hold this model to the
  schema while writing it. The model writes the way our worked example does, which leaves out empty
  keys.
- Our own Pydantic validation would accept the missing-key replies (those fields have defaults).
- The review is more exposed than the draft, because it returns partial edits of a now longer document
  (closing sections included), and check 6 says "return it with no items".
- Over 15K tokens only because the two failed review attempts were each charged their full 5,123 booking.

Document (the draft, not reviewed): the conflict is stated, but migration (Weeks 2–3) still overlaps the
access review (Weeks 1–3), and Management Decisions and Open Questions repeat the storage tool, the
document count and IT availability: exactly what the review should have fixed.

## 2026-12-08 · Every key in the example; our schema judges replies Groq rejects

1. **Prompt.** The worked example now writes every key (`[]` or `null` when empty, all four column
   labels, every row field) under the line "Write every key; use [] or null when empty". The review asks
   for complete sections with every key, and "an empty items list" instead of "no items".
2. **Our validation is the judge of the format.** When Groq rejects a reply with `json_validate_failed`,
   the `failed_generation` from its error body is validated with our own Pydantic schema (and the
   call's code check). If it passes, it is used, with a warning that strict validation was bypassed by our
   own, and the attempt is recorded as "recovered" (not counted as a failed attempt). If it doesn't pass,
   the call is retried as before. Strict mode stays on.

- **Tests: 224 → 231.** New: the failed generation is read from Groq's error body; a rejected reply our
  schema accepts is used without a retry; one our schema rejects, or one with check problems, is retried;
  the example writes every key; the review asks for every key and an empty items list; in the pipeline, a
  review reply shaped like S04's rejections is used and the run succeeds with no failed attempts.
- **Cost:** bookings about 4,298 / 4,474 / 4,956 (worst case 6,474, under the 7,500 cap).

> **Interview notes (strict mode vs our validation)**
> **Q: Why accept a reply Groq rejected?** Groq rejected it against a stricter wire schema (every key
> present). Our Pydantic model is the real contract: missing optional keys have defaults there. Groq's
> check is a convenience. When it and our check disagree, ours decides, and a malformed reply is still
> retried.

## 2026-12-08 · Live S04 after the example and own-validation fixes: success

S04: success. 4 calls (1 failed), 15,478 tokens (256 cached), 47.5 s (31.7 s waiting).
- Draft attempt 1 was rejected by Groq; our schema rejected it too (sections written as strings, a
  missing id), so it was retried, correctly. The retry worked (medium, 1,584 reasoning tokens, 5.5 s). The
  failed attempt's full 4,594 booking is why the run is just over 15K.
- The review succeeded on the first attempt (low, 151 reasoning tokens, 1.6 s).
- Content: the conflict is resolved honestly (extend to at least three weeks; management must accept
  it); owners are roles; no Open Questions repeat the decisions.
- Problems:
  - The "only restates the request" note misfired on the proposed row "Phase 3 – Migration (move documents
    to shared folder)". The review removed its label, so the hard rule turned its "Week 3" into TBC and
    added an Open Question for it.
  - "Extend the schedule to at least three weeks" appears three times: a timeline row, a management
    decision, and the only assumption.

## 2026-12-08 · Restatement note removed; review back to medium (offline only)

1. **The "only restates the request" note is removed entirely.** It is the fourth word-match note to
   misfire (repetition, support, restatement): in S04 it called a proposed phase row a restatement, the
   review removed the row's label, and the hard rule then turned its week into TBC. The review's own
   checklist (check 3) already covers restated requests. Code keeps the exact-fact checks (names, numbers,
   dates: the hard rule, late dates, request facts never mentioned, unintroduced suggested figures) and the
   format checks.
2. **Review reasoning effort back to medium** (`REASONING_EFFORT_REVISE` default). Format failures are now
   handled by the complete worked example and by our own validation of Groq's `failed_generation`. Draft
   stays medium, analyze low.

- **Tests: 231** (none added). Changed: the restatement-note test now checks that no such note is sent
  (with the S04 phase row as an example); the sampling test expects "medium" for the review again.
- **Not run live today:** the daily quota is nearly used up. Next, with approval: S04 once, wait 60 s,
  N2 once.
- **Still word-match in code, for a later decision:** the note on unlabelled items ("has no label but is
  not stated in the request"), which uses suggestion words or the word-overlap measure, and the weak-support
  note for record documents.

> **Interview notes (removing word-match notes)**
> **Q: Why remove checks instead of tuning them?** Each word-match note guessed at meaning from shared
> words and, when it guessed wrong, told the model to make a good document worse. Exact checks on names,
> numbers and dates can't be fooled that way; judging meaning is the review's job.

## 2026-12-08 · Unlabelled-item note removed (offline only)

The note '"…" has no label but is not stated in the request; label it or remove it' is removed: both the
suggestion-word trigger ("should", "consider", "propose"…) and the word-overlap trigger. Labels are the
review's job (checks 1 and 4), and the hard rule still catches invented names, numbers and dates. The weak-
support note stays, for record documents only.

Code notes to the review are now: sentences about the document, weak support (records only, paragraphs),
exact facts the request doesn't state, dates after the derived end, placeholder text, suggested figures
without an intro line, assumptions with an unstated date or figure, and request facts never mentioned.

- **Tests: 231** (none added). Changed: the unlabelled-suggestion test now expects no note; the T2 minutes
  test now checks that an invented name ("Vikram") is still noted, while an invented point with no exact
  fact ("Discuss onboarding UX next time…") is left to the review.
- **Trade-off to watch:** in minutes, an invented bullet with no name, number or date now relies on the
  review alone (the support note checks paragraphs, not bullets).
- **Next, with approval:** S04 once, wait 60 s, N2 once.
