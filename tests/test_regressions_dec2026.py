"""Regressions from the 7 Dec 2026 live run (library book-tracking proposal) and the T2/T3 checks.

Issues: 1 dropped request fact, 2 unsupported paragraph claims, 3 untruthful Assumptions section,
4a bullets repeating the heading, 4b value repeating the item text, 4c risks labelled "Proposed";
T2 minutes must not gain invented discussion points; T3 a request whose dates contradict each other.
Every LLM reply is scripted, so these tests need no API key or network.
"""

from docx import Document

from app.config import Settings
from app.docx_builder import DocumentNotes, DocxRenderer, build_document
from app.facts import missing_facts, request_facts
from app.grounding import (
    fact_issues,
    ground_sections,
    remove_unsupported_sentences,
    schedule_conflicts,
    unsupported_sentences,
)
from app.schemas import Analysis, Item, Section
from sample_data import NO_ISSUES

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
        "requested_items": [
            {"id": f"R{i}", "description": h, "quote": h} for i, h in enumerate(_HEADINGS, start=1)
        ],
        "tasks": [
            {"id": f"T{i}", "tool": "write_section", "title": h, "purpose": h, "covers": [f"R{i}"]}
            for i, h in enumerate(_HEADINGS, start=1)
        ],
    }
    return {**analysis, **updates}


def _proposal(text: str, item_type: str = "point", **fields) -> dict:
    return {"type": item_type, "kind": "proposal", "label": "Proposed", "text": text, **fields}


def _echo(heading: str) -> dict:
    return {"type": "point", "kind": "record", "text": heading, "source_quote": heading}


# The five section replies, shaped like the live 7 Dec output.
T1_SECTIONS = [
    {"paragraphs": [INVENTED], "items": [_echo("Background")]},
    {"paragraphs": [RESTATED], "items": [_echo("Goals"), _proposal("Show real-time book status")]},
    {"paragraphs": ["The project starts on 5 January 2027 and runs for 8 weeks."],
     "items": [_proposal("Phase 1 (Weeks 1-2): requirements", owner="Project lead", due="Week 2")]},
    {"paragraphs": [], "items": [{"type": "figure", "kind": "record", "text": "Budget: ₹40,000",
                                  "value": "₹40,000", "source_quote": "Budget: ₹40,000"}]},
    {"paragraphs": [], "items": [
        _proposal("Limited technical expertise among the three volunteers may delay development."),
        _proposal("Arrange a short onboarding workshop for the volunteers.", "action", owner="Project lead"),
    ]},
]


def _lines(path) -> list[str]:
    return [f"[{p.style.name}] {p.text}" for p in Document(str(path)).paragraphs if p.text.strip()]


def _t1_run(run_pipeline, settings):
    run = run_pipeline([_t1_analysis(), *T1_SECTIONS, NO_ISSUES], request=T1_REQUEST,
                       renderer=DocxRenderer(settings.output_dir))
    return run, _lines(settings.output_dir / run.result.document_name)


# --------------------------------------------------------------------------- 1: dropped request fact


def test_t1_request_facts_checklist() -> None:
    texts = [fact.text for fact in request_facts(T1_REQUEST)]

    assert "Anita Rao" in texts and "Green Valley School" in texts
    assert {"3", "5 january", "2027", "8", "40,000"} <= set(texts)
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


def test_missing_name_is_routed_to_the_section_sharing_most_words() -> None:
    sections = [
        Section(task_id="T1", heading="Background", paragraphs=[RESTATED]),
        Section(task_id="T3", heading="Timeline", items=[
            Item(**_proposal("Phase 1: requirements", owner="Project lead"))]),
    ]
    missing = missing_facts(request_facts(T1_REQUEST), "Green Valley School")
    issues = fact_issues([f for f in missing if f.text == "Anita Rao"], sections)

    assert list(issues) == ["T3"]
    assert '"Project lead: Anita Rao."' in issues["T3"][0]


def test_t1_missing_name_is_shown_verbatim_with_a_warning(run_pipeline, settings) -> None:
    run, lines = _t1_run(run_pipeline, settings)

    assert "[Normal] Key details from the request: Project lead: Anita Rao." in lines
    assert any("'Anita Rao' from the request" in w for w in run.result.response.warnings)


# --------------------------------------------------------------------------- 2: unsupported paragraphs


def test_invented_claim_is_flagged_but_a_restatement_and_a_short_intro_are_not() -> None:
    section = Section(task_id="T1", heading="Background",
                      paragraphs=[f"{INVENTED} {RESTATED}", "The phases below are proposed."])

    found = unsupported_sentences([section], T1_REQUEST, threshold=0.5)

    assert found == {"T1": [INVENTED]}


def test_threshold_comes_from_one_setting() -> None:
    section = Section(task_id="T1", heading="Background", paragraphs=[INVENTED])

    assert Settings(_env_file=None).paragraph_support_threshold == 0.5
    assert unsupported_sentences([section], T1_REQUEST, threshold=0.0) == {}
    assert unsupported_sentences([section], T1_REQUEST, threshold=0.5) == {"T1": [INVENTED]}


def test_removal_keeps_supported_sentences_and_notes_an_emptied_section() -> None:
    sections = [
        Section(task_id="T1", heading="Background", paragraphs=[INVENTED]),
        Section(task_id="T2", heading="Goals", paragraphs=[f"{INVENTED} {RESTATED}"]),
    ]

    result = remove_unsupported_sentences(sections, T1_REQUEST, threshold=0.5)

    assert result.removed == [("Background", INVENTED), ("Goals", INVENTED)]
    assert result.sections[1].paragraphs == [RESTATED]
    assert result.emptied_headings == ["Background"]
    assert result.sections[0].missing_source_note is not None


def test_t1_invented_claim_is_removed_and_listed_never_silently(run_pipeline, settings) -> None:
    run, lines = _t1_run(run_pipeline, settings)
    warnings = run.result.response.warnings

    assert f"[Normal] {INVENTED}" not in lines
    assert f"[List Bullet] Background: “{INVENTED}”" in lines  # listed under Assumptions
    assert any("removed a sentence not supported" in w and "manually check shelves" in w for w in warnings)
    assert "Paragraph check: 1 unsupported sentence(s) in the draft; 1 still unsupported after review " \
           "and removed." in warnings
    assert run.result.response.status == "partial"  # Background had nothing supported left
    assert any("No information for 'Background'" in line for line in lines)


def test_code_findings_join_the_reviewer_repair_and_code_only_sections_come_after(run_pipeline) -> None:
    flagged = {"issues": [{"section_id": "T1", "type": "quality", "severity": "material",
                           "problem": "Too vague"}]}
    repaired = {"paragraphs": [RESTATED], "items": []}

    run = run_pipeline(
        [_t1_analysis(), *T1_SECTIONS, flagged, repaired, T1_SECTIONS[2], NO_ISSUES], request=T1_REQUEST
    )

    first_repair, second_repair = run.fake.requests[7][-1]["content"], run.fake.requests[8][-1]["content"]
    assert "- quality: Too vague" in first_repair  # the reviewer-flagged section is repaired first
    assert "unsupported_fact: these sentences state things the request does not say" in first_repair
    assert "Current section T3" in second_repair and "Anita Rao" in second_repair  # then the code-only one
    assert run.rendered[0][0].paragraphs == [RESTATED]
    assert len(run.fake.requests) == 10


# --------------------------------------------------------------------------- 3: truthful Assumptions


def test_t1_assumptions_section_lists_what_was_added(run_pipeline, settings) -> None:
    _, lines = _t1_run(run_pipeline, settings)
    assumptions = lines[lines.index("[Heading 1] Assumptions") + 1:]

    assert not any("No assumptions" in line or "No planning assumptions" in line for line in assumptions)
    assert "[Normal] Added beyond the request (labelled in the document):" in assumptions
    assert "[List Bullet] Risks: 1 labelled Potential, 1 labelled Proposed" in assumptions


def test_document_with_nothing_added_says_so_truthfully() -> None:
    analysis = Analysis.model_validate(_t1_analysis(tasks=[]))
    section = Section(task_id="T1", heading="Budget", items=[
        Item(type="figure", kind="record", text="Budget: ₹40,000", source_quote="Budget: ₹40,000")])

    texts = [p.text for p in build_document(analysis, [section]).paragraphs]

    assert texts[-1] == ("No assumptions or suggestions were added; every item and sentence was checked "
                         "against the request.")


def test_assumptions_section_lists_to_be_confirmed_fields() -> None:
    analysis = Analysis.model_validate(_t1_analysis(tasks=[]))
    section = Section(task_id="T1", heading="Timeline", items=[
        Item(**_proposal("Phase 1", owner="To be confirmed", due="To be confirmed"))])

    texts = [p.text for p in build_document(analysis, [section], DocumentNotes()).paragraphs]

    assert "Timeline: 2 fields" in texts


# --------------------------------------------------------------------------- 4a, 4b, 4c: formatting


def test_t1_heading_echo_bullets_are_dropped_without_emptying_the_section(run_pipeline, settings) -> None:
    run, lines = _t1_run(run_pipeline, settings)

    assert "[List Bullet] Background" not in lines and "[List Bullet] Goals" not in lines
    assert f"[Normal] {RESTATED}" in lines  # Goals kept its supported paragraph
    assert "Required section" not in run.result.response.message


def test_t1_value_repeating_the_item_text_is_hidden(run_pipeline, settings) -> None:
    _, lines = _t1_run(run_pipeline, settings)

    assert "[List Bullet] Budget: ₹40,000" in lines
    assert not any("Value: ₹40,000" in line for line in lines)


def test_t1_risks_are_labelled_potential_and_mitigations_proposed(run_pipeline, settings) -> None:
    _, lines = _t1_run(run_pipeline, settings)

    assert "[List Bullet] Potential: Limited technical expertise among the three volunteers may delay " \
           "development." in lines
    assert any(line.startswith("[List Bullet] Proposed: Arrange a short onboarding") for line in lines)


def test_risk_type_is_always_potential_and_points_elsewhere_keep_their_label() -> None:
    analysis = Analysis.model_validate(_t1_analysis())
    risk = Item(**_proposal("Low adoption", "risk"))
    point = Item(**_proposal("Weekly check-ins"))
    sections = [Section(task_id="T5", heading="Risks", items=[risk]),
                Section(task_id="T2", heading="Goals", items=[point])]

    grounded = ground_sections(sections, analysis, T1_REQUEST).sections

    assert grounded[0].items[0].label == "Potential"
    assert grounded[1].items[0].label == "Proposed"


# --------------------------------------------------------------------------- T2: minutes add nothing


def _minutes_analysis(description: str = "Summary") -> Analysis:
    return Analysis(is_document_request=True, title="Design Review Minutes", document_type="meeting minutes",
                    category="record", requested_items=[{"id": "R1", "description": description,
                                                         "quote": "meeting minutes"}])


def test_t2_invented_discussion_point_is_removed_from_minutes() -> None:
    invented = Item(type="point", kind="proposal", label="Proposed", text="Discuss onboarding UX next time")
    recorded = Item(type="point", kind="record", text="Rahul to fix the login bug",
                    source_quote="Rahul to fix the login bug")
    section = Section(task_id="T1", heading="Summary", covers=["R1"], items=[invented, recorded])

    result = ground_sections([section], _minutes_analysis(), T2_REQUEST)

    assert result.sections[0].items == [recorded]
    assert any("removed point not in the request" in w for w in result.warnings)


def test_t2_suggestions_stay_when_the_user_asked_for_recommendations() -> None:
    suggestion = Item(type="point", kind="proposal", label="Recommended", text="Add a login regression test")
    section = Section(task_id="T1", heading="Recommendations", covers=["R1"], items=[suggestion])

    result = ground_sections([section], _minutes_analysis("Recommendations"), T2_REQUEST)

    assert result.sections[0].items == [suggestion]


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
        "requested_items": [{"id": "R1", "description": "Two phases", "quote": "two phases"}],
        "tasks": [
            {"id": "T1", "tool": "write_section", "title": "Phases", "purpose": "Phases", "covers": ["R1"]},
            {"id": "T2", "tool": "write_section", "title": "Dependencies", "purpose": "Order",
             "required": False},
        ],
    }
    phases = {"paragraphs": [], "items": [
        {"type": "milestone", "kind": "record", "text": "Phase 1 runs from 1 February 2027 to 15 March 2027",
         "source_quote": "Phase 1 runs from 1 February 2027 to 15 March 2027"}]}
    order = {"paragraphs": [], "items": [
        {"type": "milestone", "kind": "record", "text": "Phase 2 depends on Phase 1 being finished",
         "source_quote": "depends on Phase 1 being finished"}]}

    run = run_pipeline([analysis, phases, order, NO_ISSUES], request=T3_REQUEST,
                       renderer=DocxRenderer(settings.output_dir))
    lines = _lines(settings.output_dir / run.result.document_name)

    conflict = "Phase 2 starts on 1 March 2027, but it depends on Phase 1, which ends on 15 March 2027."
    assert "The request contradicts itself" in run.fake.requests[1][-1]["content"]  # task prompt
    assert conflict in run.fake.requests[1][-1]["content"]
    assert f"[Normal] Conflict in the request — to be resolved: {conflict}" in lines
    assert run.result.response.status == "partial"
    assert f"Conflict in the request: {conflict}" in run.result.response.warnings
