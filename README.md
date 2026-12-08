# Lavender AI: Autonomous Document Agent

![Python](https://img.shields.io/badge/python-3.10%2B-blue)
![FastAPI](https://img.shields.io/badge/FastAPI-API-009688)
![Tests](https://img.shields.io/badge/tests-189%20passing-brightgreen)

**▶ Live demo: [lavender-ai-autonomous-agent.onrender.com](https://lavender-ai-autonomous-agent.onrender.com)**
<br><sub>Free hosting: the first visit may take about 30 s to wake the server. A document takes 2–6 minutes.
The free AI quota is shared by all visitors, so if it's used up, Lavender says when to try again.</sub>

An autonomous AI agent that turns a plain-language request ("Create meeting minutes for…", "Draft a proposal for…") into a finished,
fact-checked Word document.

<table>
  <tr>
    <td width="50%"><img src="docs/images/lavender-ui.webp" alt="Lavender chat UI"></td>
    <td width="50%"><img src="docs/images/sales-minutes-result.webp" alt="Result card for the sales meeting minutes"></td>
  </tr>
  <tr>
    <td align="center"><em>Chat UI</em></td>
    <td align="center"><em>A finished request: plan, checks and Word download</em></td>
  </tr>
</table>

## Why I built it

LLMs write fluent documents, but they also invent owners, dates and decisions that nobody agreed on.
Lavender AI is my take on an agent you can trust with business documents: **the LLM proposes, code
decides.** Every fact is checked against the request, every suggestion is labelled as a proposal, and a
document that fails its own checks is never delivered.

**Highlights**
- Plan → write → ground → review → repair → render, with every LLM output validated by strict Pydantic schemas.
- Four layers of guardrails enforced in code: input screens, plan validation, fact grounding and a final gate.
- Token budgeting and a process-wide rate pacer built for a free-tier LLM API.
- 189 offline tests with a fake LLM, plus measured live runs with the exact inputs and outputs in `samples/`.

## How it works

Turns a plain-language request ("Create meeting minutes for…", "Draft a proposal for…") into a finished
Word document in three LLM calls: it **analyses** the request into an outline, **drafts the whole
document** in one reply, then **reviews and revises** its own draft once, guided by notes from code
checks. Code then enforces the one hard rule (no unlabelled invented facts) and **renders** a `.docx`.

- **API:** FastAPI at `http://localhost:8000` (Swagger UI at `/docs`).
- **UI:** a small chat page at `http://localhost:8000`, named *Lavender*.
- **LLM:** one model, Groq `openai/gpt-oss-120b`, on the free tier. The Word file is built locally with
  python-docx; the LLM only ever returns JSON text.
- **Headline improvement:** request validation and guardrails (see [Guardrails](#guardrails-the-headline-improvement)).

Design decisions, rejected alternatives and design Q&A for every step are in [docs/DECISIONS.md](docs/DECISIONS.md).

---

## Setup

Requirements: Python 3.10+ and a free Groq API key from https://console.groq.com.

```bash
python -m venv .venv
.venv\Scripts\activate            # Windows
# source .venv/bin/activate       # macOS / Linux
pip install -r requirements.txt
copy .env.example .env            # Windows   (cp .env.example .env on macOS / Linux)
```

Open `.env` and set `GROQ_API_KEY=` to your key. Every other value has a working default. `.env` is
git-ignored; never commit it.

## Run

```bash
python -m uvicorn app.main:app --reload
```

- Chat UI: http://localhost:8000. Type a request or click an example chip.
- Swagger: http://localhost:8000/docs, then `POST /agent` with `{"request": "..."}`.
- Health: http://localhost:8000/health (no LLM call).

A run makes 3 LLM calls (4 if a long draft is split, at most one retry each). The target is under 2
minutes on the free tier; most of any remaining time is waiting for Groq's per-minute token limit, which
the result card shows (see [Budgets](#budgets-sized-for-the-groq-free-tier)).

## Run the tests (offline, no API key)

```bash
python -m pytest
```

---

## API

| Endpoint | Purpose |
|---|---|
| `POST /agent` | Body `{"request": "..."}`. Returns status, message, plan (every task and code step with ✓/✕/–), warnings, usage (calls, tokens, seconds, seconds spent waiting for the rate limit, cached tokens, failed attempts) and `document_url` |
| `GET /documents/{name}` | Downloads a generated `.docx`. Only names the agent created are served; anything else is 404 |
| `GET /health` | Liveness check, model name and the request-length limit |

| HTTP | Status | Meaning |
|---|---|---|
| 200 | `success` | Every planned section delivered |
| 200 | `partial` | Document delivered, but an optional section was dropped or a requested item had no source facts; the reason is in `message` and `warnings` |
| 400 | `failed` | Refused by an input screen before any LLM call |
| 422 | `failed` | Not a document request (one LLM call), or an invalid body (empty, too long) |
| 429 | `failed` | The model provider's free daily usage limit is used up; the message says when to try again |
| 502 | `failed` | No valid document could be produced; **no link is returned** |

---

## Architecture

```
request ─► screen ─► analyze ─► draft ─► code notes ─► review + revise ─► hard rule ─► completeness ─► render
          (code)    (1 LLM,    (1 LLM,   (code,        (1 LLM: returns    (code:       (code)         .docx +
                    temp 0.2,  whole     advisory)     changed sections   label or                  reopen-verify
                    seed)      document)                only)              mark TBC)
```

| File | Job |
|---|---|
| `app/main.py` | FastAPI app factory, routes, static UI |
| `app/config.py` | Typed settings from `.env`, checked at startup |
| `app/llm.py` | Groq transport with strict structured outputs, token estimator, process-wide token pacer (Groq's rate-limit headers first), per-request budget ledger (incl. waiting time and cached tokens), one retry with code-check feedback, `FakeLLM` for tests |
| `app/schemas.py` | Pydantic models for the analysis, draft and revision, and the API |
| `app/guardrails.py` | Input screens |
| `app/agent/prompting.py` | The one style guide (9 rules) and worked example every call shares, and the shared message prefix |
| `app/agent/planner.py` | Analyze call; outline checks sent back as one retry; ids and required flags set by code |
| `app/agent/drafter.py` | Writes every section in one call (two halves only if it can't fit) |
| `app/agent/review.py` | One review-and-revise call; merges the sections it changed |
| `app/grounding.py` | Formatting cleanups, advisory notes, the hard "no invented facts" rule, completeness |
| `app/agent/pipeline.py` | The only place that decides success / partial / failed |
| `app/docx_builder.py` | Builds the Word file, saves atomically, reopens it to verify |
| `static/` | Chat UI (plain HTML/CSS/JS, no build step) |

**Who decides what:** the LLM writes and corrects the content (it sees the whole document, so it can
avoid repeating or contradicting itself). Code checks it, hands its findings to the model as notes,
enforces the hard rule, and decides the status. Every LLM output is parsed into a Pydantic model; a
schema error or an outline/draft problem is sent back for one retry.

---

## Guardrails (the headline improvement)

Guardrails are split into a few **hard** rules that code enforces and **advisory** notes that guide the
model's own review. Earlier versions made many word-overlap checks hard; their false positives (a stated
date treated as an error, a correct item removed) triggered extra calls and failed runs.

1. **Input checks, before any LLM call (0 tokens):** a length limit, plus keyword screens for prompt
   injection ("ignore previous instructions…") and clearly unsafe requests. The request is passed to the
   model only inside `<request>` tags, as data.
2. **Outline checks (analyze call):** section count limits, known requested-item ids, every requested
   item covered. Problems are sent back for **one** retry; if an item is still uncovered, code adds a
   section for it. **Required** is set by code: a section is required if and only if it covers a
   requested item. A planned "Assumptions" section is folded into the automatic one.
3. **Hard rule: no invented facts.** In content **without a label**, every name, number, amount, date
   and time must be in the request (any format: "8am-12pm" = "8am to 12 pm", "two" = "2") or be a date
   code derived from it. Code never deletes and never fails the run for this:
   - in a bullet, row or paragraph, the unstated value is marked **"(to be confirmed)"** in the text (a
     bullet or row is also labelled Proposed in the data);
   - an unstated owner or due date, or a value containing an unstated fact, becomes **"To be confirmed"**
     (shown as "TBC" in the table and asked under Open Questions).

   Labelled content (Proposed, Recommended, Potential, Illustrative) is a suggestion and is left alone.
   Step numbers ("Phase 2"), roles ("Project Lead") and short acronyms ("QA") are not treated as facts.
   A date the request states is never an error.
4. **Advisory notes for the review call** (hints; nothing is removed because of them): weakly supported
   sentences in record documents (word overlap below `PARAGRAPH_SUPPORT_THRESHOLD`; a plan or proposal
   is expected to add approach content), sentences about the document ("This
   proposal outlines…"),
   dates after an end date derived from the request, placeholder text, request
   facts the draft never mentions, and anything the hard rule would change. Each note is written to the
   app log. (Repetition is left to the review's own checklist: a word-match note can't tell a summary
   from repetition.)
5. **Self-check: one review-and-revise call.** The model checks that every unlabelled record is stated in
   the request, nothing is said twice, no instruction is repeated as a suggestion, content sits under the
   right heading and labels are right; it never empties a requested section. It returns only the sections
   it changed; code merges them, keeping the draft of any section returned empty (with a warning). No
   repair loop and no second review. If the call fails, the draft is kept and the run is partial.
6. **Completeness and safety nets:** a required section still empty after review fails the run (a
   requested item is missing), unless the request gave no facts for it (then a "to be confirmed" note and
   partial). Request facts still missing are reported in the API warnings (and the result card).
   Contradictory dated phases in the request make the run partial and appear under Open Questions.
7. **A document that reads like a professional's:** the standard structure for its type (minutes: meeting
   details, discussion, decisions, action table; proposal: summary, objectives, timeline table, budget,
   risk/mitigation table, next steps). Labels stay in the data for the checks but are never printed:
   suggestions read as suggestions through wording: a table or list of suggested rows opens with a
   line such as "We propose the following split of the budget:" (if the model leaves it out and the rows
   state new figures, code adds "Proposed budget, for approval:"; user-chosen headings are never renamed).
   Assumptions are plain sentences; what the user must supply is one short **Open Questions** list at the
   end. Both are built by code before the review, so the review sees the whole document as the reader will
   and removes repeats (code never re-adds them); questions for fields still "To be confirmed" are added
   after it. A suggested row in a section presented as a proposal carries no "(to be confirmed)". No legend, audit counts, "key details" block or footer (`DOCUMENT_FOOTER`, off by default): those
   findings are in the API warnings. Formatting cleanups: a label written into the text moves to the label
   field, an owner loses a role prefix, "TBC"/"N/A" are normalised, bullets that only repeat the heading
   are dropped, and item text starts with a capital letter.

**The run fails only when:** the input is rejected, it is not a document request, the provider or the
daily quota fails, or a requested item is still missing after review. Everything else is success, or
partial with warnings.

**Budget guardrails:**
- a per-request token ceiling and deadline (maximums, not expected usage);
- a per-call cap on the worst case (prompt + full completion cap): an oversized call is never sent, and a
  provider "too large" error is never resent;
- a process-wide pacer that waits only for the shortfall reported by Groq's rate-limit headers (Groq
  refills its per-minute bucket continuously); without fresh headers, a sliding window that books expected
  usage and settles to real usage is the fallback; a 429 still waits for retry-after; cached prompt tokens
  don't count;
- strict structured outputs (`json_schema`, `strict: true`) for all three calls: Groq constrains the reply
  to the schema, so a reply can't be a bare list or the wrong shape; Pydantic still validates it (one
  retry);
- `retry-after` honoured on 429, at most 3 waits. A **daily** limit (Groq's "per day" 429) stops the request at
  once with HTTP 429 and "Today's free usage limit ... please try again in about N minutes".

---

## Budgets (sized for the Groq free tier)

| Setting | Value | Why |
|---|---|---|
| `PACER_WINDOW_TOKENS` / `_S` | 8,000 / 60 | The account's real TPM limit (free tier, gpt-oss models) |
| `COMPLETION_RESERVE_SHARE` | 0.5 | The pacer books the prompt + half the completion cap, then settles to real usage (cached prompt tokens excluded) |
| `ESTIMATE_CHARS_PER_TOKEN` / `ESTIMATE_MARGIN` | 4 / 0.1 | Prompt estimate; about 8% above the real count on the analyze call |
| `REQUEST_TOKEN_CEILING` | 30,000 | Hard maximum per request, not expected usage (target: about 15K) |
| `REQUEST_DEADLINE_S` | 240 | Hard maximum; the target is under 120 s |
| `PER_CALL_TOKEN_CAP` | 7,500 | Worst case of one call (prompt + full completion cap); under Groq's 8K tokens per minute |
| `COMPLETION_TOKENS_ANALYZE` / `_DRAFT` / `_REVISE` | 2,500 / 4,000 / 3,000 | Draft and revise shrink to the room their prompt leaves |
| `MAX_SECTIONS` | 6 | Outline size limit (`MIN_SECTIONS` 2) |
| `LLM_SCHEMA_RETRIES` | 1 | At most one retry per call: 3 calls, 5 with retries |
| `ANALYZE_TEMPERATURE` / `ANALYZE_SEED` | 0.2 / 7 | The request is read the same way every run |
| `LLM_CALL_TIMEOUT_S` | 30 | Real calls take about 5–15 s |

The analyze call fits any allowed request (about 10,300 characters by the estimator, above the 6,000
limit). On the free tier, under 120 s means at most about 15K tokens per run.

---

## Test results

### Offline code checks (pytest + FakeLLM)

**231 tests, all passing in about 2–3 s, no warnings, no API key.** FakeLLM replaces only the network
call, so the real retry, pacing, budget, planning, drafting, review, checks, rendering and API code all
runs. Tests use code defaults (`.env` is ignored), so results don't depend on the machine.

| Test group | Files |
|---|---|
| Empty / too long / injection → 0 LLM calls; off-topic → 1 call, no document | `test_api.py`, `test_pipeline.py`, `test_guardrails.py` |
| Outline: problems sent back once, leftovers get a section, required from covers, Assumptions folded, temperature and seed | `test_planner.py` |
| Three calls; shared prompt prefix; whole-outline draft; revise gets the draft and notes and replaces only changed sections; failed review → partial; draft failure → 502 | `test_pipeline.py` |
| Bad JSON and code-check problems retried once; truncation; 413 not resent; sampling options; schema placed last | `test_llm.py` |
| Pacing: Groq header-based waits (shortfall at the refill rate, stale-header fallback to the sliding window), realistic estimate, half-cap booking, worst-case cap, waiting time and cached tokens reported; strict schemas follow Groq's rules; a reply Groq's strict check rejects is judged by our own schema (used if it passes); per-call reasoning effort (analyze low, draft and review medium) and reasoning tokens logged; rejected replies and provider error bodies logged; error replies' headers paced on, a need above the bucket waits for Groq's reset | `test_llm.py` |
| Size limits: every call fits the per-call cap; a large draft is written in two halves; revise shrinks or skips | `test_plan_limits.py` |
| Hard rule: label or mark "to be confirmed", never delete; formats tolerated; step numbers, roles and stated dates are not errors; formatting cleanups | `test_grounding.py`, `test_facts.py` |
| Advisory notes: document-about sentences, weak support (records only), late dates (stated dates excluded); no repetition, restatement or unlabelled-item note | `test_code_findings.py`, `test_duplicates.py` |
| Completeness: note + partial, missing requested item fails | `test_completeness.py` |
| Document style: no label words, legend, audit text or footer; plain Assumptions (reviewed and fact-checked like sections); an intro line ending in a colon sits right before its table; one Open Questions list (conflicts, questions for the user, TBC fields); render failure → no link; path traversal rejected | `test_pipeline.py`, `test_docx.py`, `test_api.py` |
| Live regressions (Dec 2026, 120b): missing request facts, invented claims, truthful Assumptions, heading echoes, contradictory dates, no requested items, owners, labels | `test_regressions_dec2026.py`, `test_regressions_120b.py` |
| Live regressions (phase 5): repeats removed by the review stay removed, proposal rows without "(to be confirmed)", suggested roles, analyze ids fed back with the valid list | `test_regressions_phase5.py` |

**What these tests do not prove:** the model's writing quality (no repetition across sections, sensible
suggestions, whether it acts on the code notes, length) and the real speed. Those can only be judged on
live output, below.

### Live demos (real Groq API, measured)

Exact requests, JSON responses and Word files are in [`samples/`](samples/). Each attempt has its own
folder; earlier attempts are kept, not overwritten.

#### In the UI: sales meeting minutes (`openai/gpt-oss-20b`)

Request: [`samples/03-sales-minutes-request.txt`](samples/03-sales-minutes-request.txt). Result:
**success**, 3/3 planned sections, 5 LLM calls, 9,143 tokens, 121.3 s. The plan list shows each
LLM-written section, then the code steps: fact grounding, review, repair (no material issues),
completeness gate and rendering.

![Result card for the sales meeting minutes](docs/images/sales-minutes-result.webp)

#### Measured attempts (`openai/gpt-oss-120b`)

| Demo | Attempt | Status | LLM calls | Tokens | Duration | Outcome |
|---|---|---|---|---|---|---|
| 1. Meeting minutes | `attempt-1` | partial | 6 | 10,459 | 122.4 s | Summary dropped; Attendees and Decisions each repeated all 8 records → section-scope fixes |
| 1. Meeting minutes | **`attempt-2`** | **success** | 6 | **9,344** | **120.7 s** | **Accepted** |
| 2. Feedback-pilot proposal | `attempt-2` | failed (502) | 8 | 14,364 | 182.4 s | Planner added an unrequested "Conclusion", required by default, emptied by repair → required set from covers; section count respected |
| 2. Feedback-pilot proposal | `attempt-3` | success | 5 | 9,632 | 120.8 s | Roles left "To be confirmed"; Assumptions section duplicated → role and assumption-coverage fixes |
| 2. Feedback-pilot proposal | **`attempt-4`** | **success** | 5 | **10,590** | **123.7 s** | **Accepted, with notes below** |

#### Demo 1, accepted (`samples/attempt-2/01-meeting-minutes.*`)
- ✅ All supplied facts are correct: three attendees with roles; v2 launch on 15 November 2026;
  analytics redesign deferred to Q1 2027; Nikita by 5 November; Raghav by 28 October.
- ✅ **Abhinav's deadline is "To be confirmed"** (no deadline was agreed).
- ✅ Attendees, Summary, Decisions and Action Items each contain only their own content.
- ✅ No invented facts; correctly "No planning assumptions were needed".
- ⚠️ The summary is one generic sentence, with a slight inference ("to discuss upcoming releases and
  priorities"). Paragraphs aren't grounded by code, only structured items are.
- ⚠️ The action table shows an empty "Value" column because the model labelled it.

#### Demo 2, accepted (`samples/attempt-4/02-feedback-pilot-proposal.*`)
- ✅ **Decisions under missing information:** team size and tool unknown → labelled assumptions A1
  (a small cross-functional team) and A2 (an existing free or low-cost survey tool). Roles are job
  functions marked "(or equivalent)"; no named people.
- ✅ Practical approach; five-day plan (Day 1 design → Day 5 present) with **suggested roles**
  (Product lead, Marketing specialist, Customer success lead, Data analyst).
- ✅ Two risks (low response rate, data quality) labelled *Potential*, each with a *Recommended*
  mitigation tied to a day in the plan.
- ✅ Every proposal is labelled. There is **one** Assumptions section (the automatic one).
- ✅ **Three content sections, as requested.** The document has **four headings** because the automatic
  Assumptions section is always appended and isn't one of the planned sections.
- ⚠️ **One page: likely not met (estimate).** About 572 words in 29 paragraphs/bullets; Word wasn't
  available to count pages, and the agent has no length control.
- ⚠️ A stray line "Include a practical approach" (a requested-item description echoed by the model);
  each day has a second, redundant "role" bullet.
- ⚠️ A1 says a team "will be allocated", which leans towards implying available staff although it's
  a labelled assumption. Some assumption citations are loose (e.g. risks citing A1/A2).
- ⚠️ Minor timeline oddity: the reminder is sent on Day 3, the same day the survey launches.

**Earlier complex run (development):** a CRM cloud-migration plan with conflicting constraints
succeeded after the budget and merge fixes: 6 sections, 11 calls, 23,941 tokens, 364.4 s. It is not
part of `samples/`.

---

## Known limitations

- **No conversation memory and no RAG.** Each request stands alone (deliberately deferred to keep the
  token budget predictable).
- **Request length:** the API accepts 6,000 characters; every call fits that within the per-call cap
  (by the estimator). A long request makes the draft split into two calls and leaves the review less room.
- **Speed on the free tier:** 3 calls in about 15K tokens; with an 8K-per-minute limit, a run can still
  wait up to about a minute. The result card shows the waiting time.
- **Daily quota on the free tier:** 200K tokens per day for `gpt-oss-120b`, about 8–20 documents (measured
  runs use about 9–24K tokens; failed runs count too). When it runs out, the agent stops at once and says
  the free daily limit is used up and when to try again. `GROQ_MODEL=openai/gpt-oss-20b` is a drop-in
  fallback with its own quota. The attempts table was measured on 120b; the UI screenshot run is on 20b.
- **Grounding understands formats, not synonyms:** "8am-12pm" matches "8am to 12 pm" and "31 March"
  matches "March 31", but "end of March" or a reworded name becomes "To be confirmed".
- **The hard rule checks names, numbers and dates, not meaning.** An invented claim with no new name,
  number or date (e.g. "staff waste hours checking shelves") is only a note to the reviewer; if the model
  keeps it, it stays. Name detection uses capitalisation, so an unusual role name may be labelled Proposed.
- **Contradiction checks cover dated phases only**, plus dates after an end derived from one start date
  and one duration. Other conflicts rely on the review call.
- **Keyword input screens** catch obvious injection and unsafe requests only. They are not a classifier.
- **Prompt-dependent quality (checked live only):** consistency between sections, length targets such as
  "one page", and occasional echoed request lines (automatic removal was rejected because it could delete
  legitimate constraints).
- Single process: the pacer is per process; no authentication; generated files in `outputs/` are not
  cleaned up.
- The UI answers greetings, goodbyes and short questions about Lavender itself (what it can do, how to use
  it, how it was built) from fixed text in the browser; everything else goes to the agent.

## Project layout

```
app/                FastAPI app, settings, LLM wrapper, guardrails, grounding, agent/, docx builder
static/             Chat UI (Lavender)
tests/              231 offline tests (pytest + FakeLLM)
samples/            Demo requests, and per attempt the JSON response and Word file
docs/DECISIONS.md   Decisions, rejected alternatives, design Q&A
.env.example        Every setting, with comments
```

## Author

**Puneet Sharma** · [GitHub @dspuneetsharma](https://github.com/dspuneetsharma)
