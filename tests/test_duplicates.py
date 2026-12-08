"""Repetition across sections is left to the review's own checklist; code neither notes nor removes it.

The 8 Dec live N1 run showed why: a word-match note ("… is also in section S3; say it once") can't tell a
summary that restates the key decisions from real repetition, and most likely led the review to empty the
requested Summary.
"""

from app.grounding import advisory_notes
from app.schemas import Analysis, Item, Section

REQUEST = "Minutes: we decided to delay the launch to March 3. Priya will update the checklist by Friday."


def test_a_summary_restating_a_decision_gets_no_note_and_nothing_is_removed() -> None:
    analysis = Analysis(is_document_request=True, title="Minutes", document_type="meeting minutes",
                        category="record")
    decision = Item(text="Delay the launch to March 3")
    summary = Section(id="S1", heading="Summary", items=[decision])
    decisions = Section(id="S2", heading="Decisions", items=[decision])

    notes = advisory_notes([summary, decisions], analysis, REQUEST, threshold=0.5)

    assert not any("also in section" in note for found in notes.values() for note in found)
    assert summary.items == [decision] and decisions.items == [decision]
