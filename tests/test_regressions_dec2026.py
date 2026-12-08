"""Regressions from the 7 Dec 2026 live run (library book-tracking proposal) and the T2/T3 checks.

Issues: 1 dropped request fact, 2 unsupported paragraph claims, 3 untruthful Assumptions section (now: no
audit text in the document at all), 4a bullets repeating the heading, 4b value repeating the item text,
4c label rendering (now: no label words printed);
T2 minutes must not gain invented points; T3 a request whose dates contradict each other.
In the three-call design, code notes these for the revise call instead of removing them, and the hard
rule labels or marks invented facts. Every LLM reply is scripted, so these tests need no API key.
"""

from docx import Document

from app.config import Settings
from app.docx_builder import DocxRenderer, build_document
from app.facts import missing_facts, request_facts
from app.grounding import advisory_notes, introduce_suggestions, schedule_conflicts
from app.schemas import Analysis, ColumnLabels, Item, Section, Table
from sample_data import NO_CHANGES, revision

T1_REQUEST = (
    "Create a one-page project proposal for a library book-tracking app at Green Valley School. "
    "Project lead: Anita Rao. Team: 3 volunteers. Start date: 5 January 2027. Duration: 8 weeks. "
    "Budget: ₹40,000. Goal: let students check book availability from their phones. Include these "
    "sections: Background, Goals, Timeline, Budget, Risks."
)
T2_REQUEST = (
    "Write meeting minutes for the 3 December 2026 design review of a mobile app. Attendees: Priya, "
    "Rahul and Meera. Decision: move the launch to January 2027. Action item: Rahul to fix the login "
    "bug by 10 December 2026."
)
T3_REQUEST = (
    "Create a project plan with two phases. Phase 1 runs from 1 February 2027 to 15 March 2027. "
    "Phase 2 starts on 1 March 2027 and depends on Phase 1 being finished."
)
INVENTED = (
    "Green Valley School's library currently lacks a digital system for students to view real-time "
    "book availability, requiring staff to manually check shelves and leading to delays."
)
RESTATED = "Green Valley School needs a library book-tracking app so students can check book availability."
_HEADINGS = ["Background", "Goals", "Timeline", "Budget", "Risks"]


def _t1_analysis(**updates) -> dict:
    analysis = {
        "is_document_request": True,
        "title": "Library Book-Tracking App Proposal",
        "document_type": "project proposal",
        "category": "planning",
        "requested_items": [{"id": f"R{i}", "description": h} for i, h in enumerate(_HEADINGS, start=1)],
        "outline": [{"title": h, "covers": [f"R{i}"]} for i, h in enumerate(_HEADINGS, start=1)],
    }
    return {**analysis, **updates}


# The draft, shaped like the live 7 Dec output.
T1_DRAFT = {"sections": [
    {"id": "S1", "paragraphs": [INVENTED], "items": [{"text": "Background"}]},
    {"id": "S2", "paragraphs": [RESTATED], "items": [{"text": "Goals"},
                                                     {"text": "Show real-time book status", "label": "Proposed"}]},
    {"id": "S3", "paragraphs": ["The project starts on 5 January 2027 and runs for 8 weeks."],
     "items": [{"text": "Phase 1 (Weeks 1-2): requirements", "label": "Proposed"}]},
    {"id": "S4", "items": [{"text": "Budget: ₹40,000"}]},
    {"id": "S5", "items": [
        {"text": "Limited technical expertise among the three volunteers may delay development.",
         "label": "Potential"},
        {"text": "Arrange a short onboarding workshop for the volunteers.", "label": "Proposed"}]},
]}
# The reviser removes the invented claim the code note pointed at.
T1_REVISED = revision({"id": "S1", "paragraphs": [RESTATED]})


def _lines(path) -> list[str]:
    return [f"[{p.style.name}] {p.text}" for p in Document(str(path)).paragraphs if p.text.strip()]


def _t1_run(run_pipeline, settings, revised: dict = T1_REVISED):
    run = run_pipeline([_t1_analysis(), T1_DRAFT, revised], request=T1_REQUEST,
                       renderer=DocxRenderer(settings.output_dir))
    return run, _lines(settings.output_dir / run.result.document_name)


def _notes(sections: list[Section], request: str = T1_REQUEST, threshold: float = 0.5,
           category: str = "planning") -> dict[str, list[str]]:
    analysis = Analysis.model_validate(_t1_analysis(outline=[], category=category))
    return advisory_notes(sections, analysis, request, threshold)


# --------------------------------------------------------------------------- 1: dropped request fact


def test_t1_request_facts_checklist() -> None:
    texts = [fact.text for fact in request_facts(T1_REQUEST)]

    assert "Anita Rao" in texts and "Green Valley School" in texts
    assert {"3 volunteers", "5 january", "2027", "8 weeks", "40,000"} <= set(texts)  # numbers with their noun
    assert not {"Create", "Project", "Include", "Team", "Duration", "January"} & set(texts)


def test_nothing_is_flagged_when_every_fact_is_present_in_another_form() -> None:
    document = (
        "GREEN VALLEY SCHOOL’s library app. Project lead: Anita Rao, with three volunteers. "
        "Starts 5 Jan 2027 and runs for eight weeks. Budget: Rs. 40,000. Sections: Background, Goals, "
        "Timeline, Budget, Risks."
    )
    assert missing_facts(request_facts(T1_REQUEST), document) == []


def test_phase_labels_months_and_sentence_starts_are_not_names() -> None:
    texts = [fact.text for fact in request_facts(T3_REQUEST)]

    assert not {"Phase", "Create", "February", "March"} & set(texts)
    document = "Phase 1: 1 Feb 2027 to 15 Mar 2027. Phase 2 starts 1 Mar 2027."
    assert missing_facts(request_facts(T3_REQUEST), document) == []


def test_a_missing_name_is_noted_on_the_section_sharing_most_words() -> None:
    sections = [Section(id="S1", heading="Background", paragraphs=[RESTATED]),
                Section(id="S3", heading="Timeline", items=[Item(text="Phase 1: requirements", owner="Project lead",
                                                                 label="Proposed")])]

    notes = _notes(sections)

    assert 'The request states "Project lead: Anita Rao." but the document never mentions "Anita Rao".' in notes["S3"]


def test_t1_missing_name_is_noted_to_the_reviser_then_reported_as_a_warning_not_in_the_document(
    run_pipeline, settings
) -> None:
    run, lines = _t1_run(run_pipeline, settings)

    assert 'never mentions "Anita Rao"' in run.fake.requests[2][-1]["content"]
    assert not any("Key details" in line or "Anita Rao" in line for line in lines)
    assert "'Anita Rao' from the request is not in the document." in run.result.response.warnings


# --------------------------------------------------------------------------- 2: unsupported paragraphs


def test_invented_claim_is_noted_but_a_restatement_and_a_short_intro_are_not() -> None:
    section = Section(id="S1", heading="Background", paragraphs=[f"{INVENTED} {RESTATED}",
                                                                 "The phases below are proposed."])

    # The support note is for record documents only; the claim mechanics are checked with one.
    notes = [note for note in _notes([section], category="record").get("S1", []) if "never mentions" not in note]

    assert notes == [f'"{INVENTED}" is mostly not in the request; keep only stated facts.']


def test_threshold_comes_from_one_setting() -> None:
    section = Section(id="S1", heading="Background", paragraphs=[INVENTED])

    def flagged(threshold: float) -> bool:
        notes = _notes([section], threshold=threshold, category="record").get("S1", [])
        return any("mostly not in the request" in n for n in notes)

    assert Settings(_env_file=None).paragraph_support_threshold == 0.5
    assert not flagged(0.0) and flagged(0.5)


def test_t1_proposal_gets_no_support_note_but_the_reviser_fix_is_used(run_pipeline, settings) -> None:
    # A proposal may add approach content, so the support note is not sent (record documents only); the
    # review still removes the invented claim on its own, and its fix is used.
    run, lines = _t1_run(run_pipeline, settings)

    assert f'"{INVENTED}" is mostly not in the request' not in run.fake.requests[2][-1]["content"]
    assert f"[Normal] {INVENTED}" not in lines
    assert lines.count(f"[Normal] {RESTATED}") == 2  # Background (revised) and Goals
    assert run.result.response.status == "success"


def test_t1_invented_claim_the_reviser_keeps_stays_visible_never_silently_removed(run_pipeline, settings) -> None:
    _, lines = _t1_run(run_pipeline, settings, revised=NO_CHANGES)

    assert f"[Normal] {INVENTED}" in lines  # advisory only: code removes nothing


# --------------------------------------------------------------------------- 3: truthful Assumptions


def test_t1_document_has_no_agent_or_audit_text(run_pipeline, settings) -> None:
    run, lines = _t1_run(run_pipeline, settings)
    document = Document(str(settings.output_dir / run.result.document_name))

    audit = ("labelled", "Added beyond", "Key details", "Not stated in the request", "Items marked",
             "No assumptions", "Generated by")
    assert not [line for line in lines if any(word in line for word in audit)]
    assert "[Heading 1] Assumptions" not in lines  # the analysis has none, so there is no section for them
    assert document.sections[0].footer.paragraphs[0].text == ""  # DOCUMENT_FOOTER is off by default


def test_the_footer_is_a_setting() -> None:
    analysis = Analysis.model_validate(_t1_analysis(outline=[]))
    section = Section(id="S1", heading="Budget", items=[Item(text="Budget: ₹40,000")])

    document = build_document(analysis, [section], footer=True)

    assert Settings(_env_file=None).document_footer is False
    assert document.sections[0].footer.paragraphs[0].text == "Generated by Lavender"


def test_to_be_confirmed_fields_show_tbc_and_become_open_questions() -> None:
    analysis = Analysis.model_validate(_t1_analysis(outline=[]))
    rows = [Item(text="Build the app", owner="To be confirmed", due="To be confirmed"),
            Item(text="Launch", due="2 March 2027")]
    section = Section(id="S1", heading="Timeline", table=Table(columns=ColumnLabels(text="Item", due="Target"), rows=rows))

    document = build_document(analysis, [section])
    texts = [p.text for p in document.paragraphs]
    cells = [[cell.text for cell in row.cells] for row in document.tables[0].rows]

    assert cells == [["Item", "Owner", "Target"], ["Build the app", "TBC", "TBC"], ["Launch", "", "2 March 2027"]]
    assert texts[texts.index("Open Questions") + 1:] == ["Who will own “Build the app”?",
                                                         "When is “Build the app” due?"]


# --------------------------------------------------------------------------- 4a, 4b, 4c: formatting


def test_t1_heading_echo_bullets_are_dropped_without_emptying_the_section(run_pipeline, settings) -> None:
    run, lines = _t1_run(run_pipeline, settings)

    assert "[List Bullet] Background" not in lines and "[List Bullet] Goals" not in lines
    assert run.result.response.status == "success"


def test_t1_value_repeating_the_item_text_is_hidden() -> None:
    analysis = Analysis.model_validate(_t1_analysis(outline=[]))
    section = Section(id="S4", heading="Budget", items=[Item(text="Budget: ₹40,000", value="₹40,000")])

    texts = [p.text for p in build_document(analysis, [section]).paragraphs]

    assert "Budget: ₹40,000" in texts
    assert not any("Value: ₹40,000" in text for text in texts)


def test_t1_suggestions_render_without_label_words(run_pipeline, settings) -> None:
    # Labels stay in the data for the checks; the reader sees suggestions through headings and wording.
    _, lines = _t1_run(run_pipeline, settings)

    assert "[List Bullet] Limited technical expertise among the three volunteers may delay development." in lines
    assert "[List Bullet] Arrange a short onboarding workshop for the volunteers." in lines
    assert not any(line.startswith(("[List Bullet] Potential", "[List Bullet] Proposed")) for line in lines)


# --------------------------------------------------------------------------- T2: minutes add nothing


def test_t2_an_invented_name_in_minutes_is_noted_but_word_matching_is_left_to_the_review() -> None:
    sections = [Section(id="S1", heading="Summary", items=[
        Item(text="Discuss onboarding UX next time with the vendor team"),
        Item(text="Rahul and Vikram to fix the login bug")])]
    analysis = Analysis(is_document_request=True, title="Design Review Minutes", document_type="meeting minutes",
                        category="record")

    notes = advisory_notes(sections, analysis, T2_REQUEST, threshold=0.5).get("S1", [])

    assert any("'Vikram' is not in the request" in note for note in notes)  # an exact fact: still noted
    assert not any("onboarding UX" in note for note in notes)  # no word-match note: the review judges it


# --------------------------------------------------------------------------- T3: contradictory dates


def _plan_analysis(phases: list[dict]) -> Analysis:
    return Analysis(is_document_request=True, title="Two-Phase Plan", document_type="project plan",
                    category="planning", schedule=phases)


T3_PHASES = [
    {"name": "Phase 1", "start": "1 February 2027", "end": "15 March 2027"},
    {"name": "Phase 2", "start": "1 March 2027", "depends_on": ["Phase 1"]},
]


def test_t3_phase_starting_before_its_prerequisite_ends_is_a_conflict() -> None:
    conflicts = schedule_conflicts(_plan_analysis(T3_PHASES), T3_REQUEST)

    assert conflicts == [
        "Phase 2 starts on 1 March 2027, but it depends on Phase 1, which ends on 15 March 2027."
    ]


def test_consistent_or_invented_dates_are_not_conflicts() -> None:
    fixed = T3_REQUEST.replace("Phase 2 starts on 1 March 2027", "Phase 2 starts on 16 March 2027")
    phases = [T3_PHASES[0], {**T3_PHASES[1], "start": "16 March 2027"}]
    invented = [T3_PHASES[0], {**T3_PHASES[1], "start": "2 March 2027"}]  # not in the request

    assert schedule_conflicts(_plan_analysis(phases), fixed) == []
    assert schedule_conflicts(_plan_analysis(invented), T3_REQUEST) == []


def test_t3_conflict_is_flagged_to_the_writer_the_reader_and_the_status(run_pipeline, settings) -> None:
    analysis = {
        "is_document_request": True, "title": "Two-Phase Project Plan", "document_type": "project plan",
        "category": "planning", "schedule": T3_PHASES,
        "requested_items": [{"id": "R1", "description": "Two phases"}],
        "outline": [{"title": "Phases", "covers": ["R1"]}, {"title": "Dependencies"}],
    }
    draft = {"sections": [
        {"id": "S1", "items": [{"text": "Phase 1 runs from 1 February 2027 to 15 March 2027"}]},
        {"id": "S2", "items": [{"text": "Phase 2 depends on Phase 1 being finished"}]},
    ]}

    run = run_pipeline([analysis, draft, NO_CHANGES], request=T3_REQUEST, renderer=DocxRenderer(settings.output_dir))
    lines = _lines(settings.output_dir / run.result.document_name)

    conflict = "Phase 2 starts on 1 March 2027, but it depends on Phase 1, which ends on 15 March 2027."
    assert "The request contradicts itself" in run.fake.requests[1][-1]["content"]  # draft prompt
    # 8 Dec live T3: the draft also stated the conflict in Overview, so it was said twice.
    assert "Don't state the conflict in any section: it is listed under Open Questions automatically." in (
        run.fake.requests[1][-1]["content"])
    assert conflict in run.fake.requests[2][-1]["content"]  # revise prompt
    assert lines[-2:] == ["[Heading 1] Open Questions", f"[List Bullet] {conflict} Please confirm the dates."]
    assert run.result.response.status == "partial"
    assert f"Conflict in the request: {conflict}" in run.result.response.warnings


# --------------------------------------------------------------------------- T1 live, 8 Dec (second run)
# The run succeeded, but "3 volunteers" was never stated (the check took "Weeks 3-5" for it), Anita Rao
# appeared only as a task owner, and an invented budget split read like fact under "Budget".


def test_a_stated_number_is_only_mentioned_together_with_its_noun() -> None:
    facts = [fact for fact in request_facts(T1_REQUEST) if fact.text == "3 volunteers"]
    live = "Develop core functionality | Volunteer team | Weeks 3-5 (19 Jan-8 Feb 2027)"

    assert missing_facts(facts, live) == facts
    assert missing_facts(facts, "A team of three volunteers builds the app.") == []
    assert missing_facts(facts, "Anita Rao leads 3 student volunteers.") == []  # one word between is fine


def test_a_number_after_a_label_is_not_given_a_noun() -> None:
    texts = [fact.text for fact in request_facts(T3_REQUEST)]

    assert "1 runs" not in texts and "1" in texts  # "Phase 1 runs from ...": the 1 labels the phase


def test_the_stated_facts_reach_the_draft_and_the_review(run_pipeline, settings) -> None:
    facts = ["Project lead: Anita Rao", "Team: 3 volunteers"]
    run, _ = _t1_run_with(run_pipeline, settings, _t1_analysis(facts=facts), NO_CHANGES)

    for prompt in (run.fake.requests[1][-1]["content"], run.fake.requests[2][-1]["content"]):
        assert '"facts":["Project lead: Anita Rao","Team: 3 volunteers"]' in prompt
    assert "Every fact in the brief's facts must appear" in run.fake.requests[1][-1]["content"]
    assert "Every fact in the brief's facts appears" in run.fake.requests[2][-1]["content"]


BUDGET_SPLIT = Section(id="S4", heading="Budget", table=Table(
    columns=ColumnLabels(text="Item", value="Cost"),
    rows=[Item(text="Development tools and licenses", value="₹20,000", label="Proposed"),
          Item(text="Contingency", value="₹10,000", label="Proposed"),
          Item(text="Total budget", value="₹40,000")]))


def test_unintroduced_suggested_figures_get_an_intro_line_and_the_heading_is_kept() -> None:
    sections, warnings = introduce_suggestions([BUDGET_SPLIT], T1_REQUEST)

    assert sections[0].heading == "Budget"
    assert sections[0].paragraphs == ["Proposed budget, for approval:"]
    assert warnings == ["'Budget': its suggested figures were not introduced as proposals; "
                        "added 'Proposed budget, for approval:'"]


def test_no_intro_line_when_the_section_already_says_so_or_states_no_new_figures() -> None:
    introduced = BUDGET_SPLIT.model_copy(update={"paragraphs": ["We propose the following split of the budget:"]})
    risks = Section(id="S5", heading="Risks", items=[Item(text="Costs exceed ₹5,000", label="Potential")])
    stated = Section(id="S3", heading="Timeline", items=[Item(text="Start on 5 January 2027", label="Proposed")])

    sections, warnings = introduce_suggestions([introduced, risks, stated], T1_REQUEST)

    assert [s.paragraphs for s in sections] == [introduced.paragraphs, [], []]
    assert warnings == []


def test_illustrative_figures_get_a_neutral_intro() -> None:
    example = Section(id="S2", heading="Sample costs", items=[Item(text="Hosting ₹2,000 a month", label="Illustrative")])

    sections, _ = introduce_suggestions([example], T1_REQUEST)

    assert sections[0].paragraphs == ["Illustrative figures, for discussion:"]


def test_the_reviser_is_told_first_and_the_document_shows_the_intro(run_pipeline, settings) -> None:
    draft = {"sections": [{"id": "S1", "paragraphs": [RESTATED]},
                          {"id": "S2", "paragraphs": [RESTATED]},
                          {"id": "S3", "paragraphs": ["The project starts on 5 January 2027 and runs 8 weeks."]},
                          {"id": "S4", "table": BUDGET_SPLIT.table.model_dump()},
                          {"id": "S5", "items": [{"text": "Volunteers have limited time", "label": "Potential"}]}]}
    run, lines = _t1_run_with(run_pipeline, settings, _t1_analysis(), NO_CHANGES, draft)

    assert "S4: its suggested rows state figures" in run.fake.requests[2][-1]["content"]
    budget = lines.index("[Heading 1] Budget")
    assert lines[budget + 1] == "[Normal] Proposed budget, for approval:"


def _t1_run_with(run_pipeline, settings, analysis: dict, revised: dict, draft: dict = T1_DRAFT):
    run = run_pipeline([analysis, draft, revised], request=T1_REQUEST, renderer=DocxRenderer(settings.output_dir))
    return run, _lines(settings.output_dir / run.result.document_name)


# --------------------------------------------------------------------------- T1 run 3: a wrong date in Assumptions

# From the 8 Dec run: the analyze call computed the end date itself and got it wrong (it is 2 March 2027).
WRONG_END = {"id": "A1", "rationale": "Computed from the start date and duration.",
             "statement": "The project end date is 23 February 2027, calculated as 8 weeks after the start "
                          "date of 5 January 2027."}


def test_the_analyze_step_gets_the_derived_end_date_and_the_assumption_rule(run_pipeline, settings) -> None:
    run, _ = _t1_run_with(run_pipeline, settings, _t1_analysis(), NO_CHANGES)

    analyze_prompt = run.fake.requests[0][-1]["content"]
    assert "ends on 2 March 2027" in analyze_prompt
    assert "Never a date or figure computed from the request" in analyze_prompt


def test_a_wrong_date_in_an_assumption_is_noted_and_the_review_corrects_it(run_pipeline, settings) -> None:
    # The Assumptions section is S6, after the five planned sections; the review edits it like any section.
    corrected = revision({"id": "S6", "items": [{"text": "Weekly check-ins keep the volunteers on schedule."}]})
    run, lines = _t1_run_with(run_pipeline, settings, _t1_analysis(assumptions=[WRONG_END]), corrected)

    revise_prompt = run.fake.requests[2][-1]["content"]
    assert "6. Assumptions and Open Questions" in revise_prompt
    assert '"heading":"Assumptions"' in revise_prompt  # the review sees the section as the reader will
    assert "- S6: " in revise_prompt and "states '23 February 2027'" in revise_prompt
    assert "[List Bullet] Weekly check-ins keep the volunteers on schedule." in lines
    assert not any("23 February" in line for line in lines)


def test_an_unstated_date_kept_in_an_assumption_is_marked_never_deleted(run_pipeline, settings) -> None:
    run, lines = _t1_run_with(run_pipeline, settings, _t1_analysis(assumptions=[WRONG_END]), NO_CHANGES)

    assert any(line.startswith("[List Bullet] The project end date is 23 February 2027 (to be confirmed)")
               for line in lines)
    assert any(w.startswith("'Assumptions':") for w in run.result.response.warnings)


def test_the_derived_end_date_in_an_assumption_counts_as_stated(run_pipeline, settings) -> None:
    right = {**WRONG_END, "statement": "Work is reviewed weekly until 2 March 2027."}
    run, lines = _t1_run_with(run_pipeline, settings, _t1_analysis(assumptions=[right]), NO_CHANGES)

    assert "[List Bullet] Work is reviewed weekly until 2 March 2027." in lines
    assert not any(w.startswith("'Assumptions':") for w in run.result.response.warnings)


def test_the_review_cannot_remove_assumptions_the_user_asked_for(run_pipeline, settings) -> None:
    outline = [*_t1_analysis()["outline"], {"title": "Assumptions", "covers": ["R6"]}]
    items = [*_t1_analysis()["requested_items"], {"id": "R6", "description": "Assumptions"}]
    right = {**WRONG_END, "statement": "Work is reviewed weekly."}
    analysis = _t1_analysis(outline=outline, requested_items=items, assumptions=[right])

    run, lines = _t1_run_with(run_pipeline, settings, analysis, revision({"id": "S6"}))

    assert "[List Bullet] Work is reviewed weekly." in lines
    assert "The review returned 'Assumptions' empty; the drafted version was kept." in run.result.response.warnings
