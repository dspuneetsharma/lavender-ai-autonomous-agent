"""Hard rule "no invented facts" and the formatting cleanups (plan group 6).

Unlabelled content may only state names, numbers, amounts and dates from the request (or a code-derived
date). Code fixes a violation by labelling it or marking it "to be confirmed"; it never deletes content
and never fails the run. Labelled content is a suggestion and is left alone.
"""

from app.grounding import TO_BE_CONFIRMED, enforce_stated_facts, invented_spans, tidy_sections
from app.grounding import _FactContext  # noqa: PLC2701  (the helper under test)
from app.schemas import ColumnLabels, Item, Section, Table

PLANNING_REQUEST = (
    "Draft a project plan for our CRM migration. Priya owns the data migration, due March 31. "
    "Budget is $40,000."
)
MINUTES_REQUEST = (
    "Minutes for Monday product sync. Attendees: Priya, Omar. We decided to delay the launch to March 3. "
    "Priya will update the launch checklist by Friday."
)
DAY_PLAN_REQUEST = "give me a doc of my day plan 3 am walk 8am to 12 pm metting then from 7 game"


def _table(*rows: Item, heading: str = "Workstreams") -> Section:
    return Section(id="S1", heading=heading, table=Table(columns=ColumnLabels(text="Task"), rows=list(rows)))


def _enforce(section: Section, request: str) -> tuple[Section, list[str]]:
    sections, warnings = enforce_stated_facts([section], request)
    return sections[0], warnings


# --------------------------------------------------------------------------- rows and bullets


def test_a_stated_assignment_is_kept_unchanged() -> None:
    row = Item(text="Data migration", owner="Priya", due="March 31")

    section, warnings = _enforce(_table(row), PLANNING_REQUEST)

    assert section.table.rows == [row] and warnings == []


def test_an_unstated_owner_or_deadline_on_a_fact_becomes_to_be_confirmed() -> None:
    row = Item(text="Update the launch checklist", owner="Omar", due="Thursday")

    section, warnings = _enforce(_table(row), MINUTES_REQUEST)

    assert (section.table.rows[0].owner, section.table.rows[0].due) == ("Omar", TO_BE_CONFIRMED)
    assert warnings == ["'Workstreams': due 'Thursday' is not in the request; shown as To be confirmed."]


def test_an_invented_date_in_unlabelled_text_is_marked_in_the_text_and_labelled_proposed() -> None:
    # Labels are not printed, so the inline mark is what tells the reader; the label is for the checks.
    rows = [Item(text="Cut over on 15 April"), Item(text="Budget is $40,000")]

    section, warnings = _enforce(_table(*rows), PLANNING_REQUEST)

    assert [(row.text, row.label) for row in section.table.rows] == [
        ("Cut over on 15 April (to be confirmed)", "Proposed"), ("Budget is $40,000", None)]
    assert warnings == ["'Workstreams': 'Cut over on 15 April' states '15 April', which the request doesn't; "
                        "marked to be confirmed."]


def test_a_descriptive_value_is_kept_but_an_unstated_fact_in_it_is_not() -> None:
    rows = [Item(text="Vendor delay", value="Agree a backup vendor early"),
            Item(text="Licence cost", value="$9,500")]

    section, _ = _enforce(_table(*rows), PLANNING_REQUEST)

    assert [row.value for row in section.table.rows] == ["Agree a backup vendor early", "To be confirmed"]


def test_an_invented_person_is_labelled_but_a_role_or_acronym_is_not() -> None:
    bullets = [Item(text="Data migration led by Ravi Kumar"), Item(text="The Project Lead reviews it with QA")]
    section = Section(id="S1", heading="Owners", items=bullets)

    result, _ = _enforce(section, PLANNING_REQUEST)

    assert [item.label for item in result.items] == ["Proposed", None]


def test_labelled_suggestions_are_left_alone() -> None:
    row = Item(text="Pilot on 2 May with 20 users", owner="Sales lead", due="Week 5", label="Recommended")

    section, warnings = _enforce(_table(row), PLANNING_REQUEST)

    assert section.table.rows == [row] and warnings == []


def test_day_plan_times_written_differently_are_kept() -> None:
    # Live failure: "8am-12pm" and "7 pm" became "To be confirmed" because the request says "8am to 12 pm".
    rows = [Item(text="Walk", due="3:00 AM"), Item(text="Meeting", due="8am-12pm"), Item(text="Game", due="7 pm")]

    section, warnings = _enforce(_table(*rows, heading="Daily Schedule"), DAY_PLAN_REQUEST)

    assert [row.due for row in section.table.rows] == ["3:00 AM", "8am-12pm", "7 pm"]
    assert warnings == []


def test_an_invented_time_is_still_marked_to_be_confirmed() -> None:
    section, warnings = _enforce(_table(Item(text="Meeting", due="9am-1pm"), heading="Daily Schedule"),
                                 DAY_PLAN_REQUEST)

    assert section.table.rows[0].due == TO_BE_CONFIRMED
    assert warnings == ["'Daily Schedule': due '9am-1pm' is not in the request; shown as To be confirmed."]


# --------------------------------------------------------------------------- paragraphs


def test_an_invented_value_in_a_paragraph_is_marked_not_removed() -> None:
    section = Section(id="S1", heading="Overview",
                      paragraphs=["The migration costs $40,000 and finishes on 30 June with 12 people."])

    result, warnings = _enforce(section, PLANNING_REQUEST)

    assert result.paragraphs == [
        "The migration costs $40,000 and finishes on 30 June (to be confirmed) with 12 (to be confirmed) people."]
    assert warnings == ["'Overview': a sentence states facts the request doesn't; marked to be confirmed."]


def test_step_numbers_number_words_and_derived_end_dates_are_not_invented() -> None:
    request = "Plan a pilot. Start date: 5 January 2027. Duration: 8 weeks."
    context = _FactContext.build(request, [], "Pilot Plan")

    for text in ("Phase 2 follows Phase 1.", "One of the goals is speed.", "The pilot ends on 2 March 2027."):
        assert invented_spans(text, context) == [], text
    assert invented_spans("The pilot ends on 9 March 2027.", context) == [(18, 30)]  # day, month and year
    assert invented_spans("The pilot ends on 9 March 2031.", context) == [(18, 30)]  # one span, not two


def test_a_date_the_request_states_is_never_an_error() -> None:
    """Regression: a stated lease end (31 March) was treated as an error."""
    request = "Plan the office move. The lease ends on 31 March 2027. Start date: 5 January 2027. Duration: 4 weeks."
    section = Section(id="S1", heading="Timeline", paragraphs=["The lease ends on 31 March 2027."])

    result, warnings = _enforce(section, request)

    assert result.paragraphs == ["The lease ends on 31 March 2027."] and warnings == []


# --------------------------------------------------------------------------- formatting cleanups


def test_a_label_written_into_the_text_moves_to_the_label_field() -> None:
    section = Section(id="S1", heading="Risks", items=[
        Item(text="Potential: budget overruns"), Item(text="Proposed - Weekly check-ins", label="Recommended")])

    items = tidy_sections([section])[0].items

    assert [(item.text, item.label) for item in items] == [
        ("budget overruns", "Potential"), ("Weekly check-ins", "Recommended")]


def test_tbc_spellings_are_normalised_and_not_applicable_fields_emptied() -> None:
    row = Item(text="Send the list", owner="TBD", due="N/A", value="tbc")

    tidied = tidy_sections([_table(row)])[0].table.rows[0]

    assert (tidied.owner, tidied.due, tidied.value) == (TO_BE_CONFIRMED, None, TO_BE_CONFIRMED)


def test_bullets_that_only_repeat_the_heading_are_dropped() -> None:
    section = Section(id="S1", heading="Background", items=[Item(text="Background"), Item(text="Real point")])

    assert [item.text for item in tidy_sections([section])[0].items] == ["Real point"]


def test_unknown_label_words_become_proposed_instead_of_failing_the_reply() -> None:
    assert Item(text="Use a shared folder", label="Assumption").label == "Proposed"
    assert Item(text="Use a shared folder", label="recommended:").label == "Recommended"
    assert Item(text="Use a shared folder", label="  ").label is None
