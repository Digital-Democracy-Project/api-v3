"""OPEN-1498: South Carolina's dated versions ("04/16/2025") are placed by the heading on their page text (core's
document_rank, OPEN-1361), on the bill page and in the search projection. Every other state is read from the note alone,
as before."""

import pytest
from openstates.ddp_states import sc
from openstates.utils import version_ordering as core

from api import search_projection, version_text

from .conftest import TestingSessionLocal
from .test_bill_version_fields import _get, _temp_bill
from .test_open1414_current_text_stage import REAL_NOTES, _state

SC = "South Carolina"
INTRODUCED = "Introduced April 16, 2025 S. 346 Introduced by Senators Smith and Jones\nA BILL TO AMEND ..."
COMMITTEE = "Committee Report April 30, 2025 S. 346 Introduced by Senators Smith and Jones\nA BILL TO AMEND ..."
COVER_SHEET = "DRAFT PREPARED BY LEGISLATIVE COUNCIL\nsome cover sheet"
FILED = "A BILL TO AMEND THE CODE OF LAWS OF SOUTH CAROLINA, 1976 ..."


def _version(note, n, text):
    return (note, [(f"https://example.com/t1498-{n}.html", "text/html", text)])


def _sc_versions():
    # stored out of order on purpose: the order is the rule's, not the database's
    return [
        _version("Filed", 1, FILED),
        _version("05/01/2025", 2, COMMITTEE),
        _version("04/16/2025", 3, INTRODUCED),
    ]


def test_sc_dated_versions_are_placed_with_text_and_ordered_earliest_first_filed_last(
    client,
):
    with _state(SC) as ids:
        with _temp_bill("S 1498", _sc_versions(), ids) as bill_id:
            versions = _get(client, bill_id)
    assert [
        (v["note"], v["version_stage"], v["version_ordinal"]) for v in versions
    ] == [
        ("04/16/2025", "introduced", 0),
        ("05/01/2025", "amendment", 1),
        ("Filed", "introduced", 2),
    ]
    for v in versions:
        assert v["is_full_text"] is True
        assert v["links"][0]["raw_text"]  # placed: the text is on the link
        assert v.get("archived_raw_text") is None


def test_sc_dated_version_whose_page_has_no_heading_stays_unplaced_with_its_text_in_the_unknown_field(
    client,
):
    with _state(SC) as ids:
        with _temp_bill(
            "S 1499",
            [_version("Filed", 1, FILED), _version("04/16/2025", 2, COVER_SHEET)],
            ids,
        ) as bill_id:
            versions = _get(client, bill_id)
    assert [(v["note"], v["version_stage"]) for v in versions] == [
        ("04/16/2025", "unknown"),
        ("Filed", "introduced"),
    ]
    assert versions[0]["archived_raw_text"] == COVER_SHEET
    assert versions[0]["links"][0].get("raw_text") is None


def test_sc_dated_version_with_no_archived_text_stays_unplaced(client):
    with _state(SC) as ids:
        with _temp_bill(
            "S 1500",
            [_version("Filed", 1, FILED), _version("04/16/2025", 2, None)],
            ids,
        ) as bill_id:
            versions = _get(client, bill_id)
    assert [(v["note"], v["version_stage"]) for v in versions] == [
        ("04/16/2025", "unknown"),
        ("Filed", "introduced"),
    ]


def test_another_state_with_the_same_dated_note_and_heading_text_is_still_unplaced(
    client,
):
    with _state("Kentucky") as ids:
        with _temp_bill("S 1501", _sc_versions(), ids) as bill_id:
            versions = _get(client, bill_id)
    assert [(v["note"], v["version_stage"]) for v in versions] == [
        ("05/01/2025", "unknown"),
        ("04/16/2025", "unknown"),
        ("Filed", "introduced"),
    ]


@pytest.mark.parametrize("state", sorted(REAL_NOTES))
def test_no_state_but_south_carolina_reads_its_stage_from_text(state):
    assert version_text.reads_text(state) == (state == SC)
    for note in REAL_NOTES[state]:
        if state != SC:
            assert core.version_stage(state, note, INTRODUCED) == core.version_stage(
                state, note
            ), (state, note)


def test_the_search_projection_reads_enough_of_the_page_for_the_rule():
    assert SC in version_text.text_states()
    assert version_text.TEXT_HEAD_CHARS >= sc._OPENING


def _row(doc_id, bill, note, jurisdiction, text):
    base = (doc_id, bill, note, "", "text/html", 10, None, "S 1", jurisdiction)
    return base if text is None else base + (text,)


def test_search_places_sc_dated_versions_by_their_text_and_picks_the_latest():
    rows = [
        _row(1, "b", "04/16/2025", SC, INTRODUCED),
        _row(2, "b", "05/01/2025", SC, COMMITTEE),
    ]
    assert search_projection.pick_current_docs(rows) == {"b": 2}
    assert search_projection.pick_current_docs(rows[::-1]) == {"b": 2}
    # Filed is the bill's latest text (sorts after every dated page, OPEN-1361)
    with_filed = rows + [_row(3, "b", "Filed", SC, FILED)]
    assert search_projection.pick_current_docs(with_filed) == {"b": 3}
    # without the text (a row of the old nine columns, or a state that reads none) the dated notes are unplaced
    no_text = [
        _row(1, "b", "04/16/2025", SC, None),
        _row(2, "b", "05/01/2025", SC, None),
    ]
    assert search_projection.pick_current_docs(no_text) == {}
    other = [_row(1, "b", "04/16/2025", "Kentucky", INTRODUCED)]
    assert search_projection.pick_current_docs(other) == {}


def test_the_documents_query_returns_page_text_for_sc_only_and_cuts_it():
    long_text = INTRODUCED + "x" * 5000
    with _state(SC) as sc_ids, _state("Kentucky") as ky_ids:
        with _temp_bill(
            "S 1502", [_version("04/16/2025", 4, long_text)], sc_ids
        ) as sc_bill:
            with _temp_bill(
                "S 1503", [_version("04/16/2025", 5, long_text)], ky_ids
            ) as ky_bill:
                db = TestingSessionLocal()
                try:
                    rows = db.execute(
                        search_projection.DOCS_SQL,
                        {
                            "bill_ids": [sc_bill, ky_bill],
                            "text_states": version_text.text_states(),
                            "text_head": version_text.TEXT_HEAD_CHARS,
                        },
                    ).fetchall()
                finally:
                    db.close()
    by_bill = {r[1]: r for r in rows}
    assert by_bill[sc_bill][9] == long_text[: version_text.TEXT_HEAD_CHARS]
    assert by_bill[ky_bill][9] is None
    assert by_bill[sc_bill][5] == len(long_text)  # n_chars still counts the whole text


# Two printings the same day: the second ("-A") has the lower stage, the first the higher. The stage of each, read from
# its page, decides which comes first; the note alone (both unplaced) would put the plain date first.
def _same_day_versions():
    return [
        _version("04/16/2025", 6, COMMITTEE),
        _version("04/16/2025-A", 7, INTRODUCED),
    ]


def test_sc_printings_of_one_day_are_ordered_by_the_stage_read_from_their_pages(client):
    with _state(SC) as ids:
        with _temp_bill("S 1504", _same_day_versions(), ids) as bill_id:
            versions = _get(client, bill_id)
    assert [(v["note"], v["version_stage"]) for v in versions] == [
        ("04/16/2025-A", "introduced"),
        ("04/16/2025", "amendment"),
    ]


def test_search_orders_sc_printings_of_one_day_by_the_stage_read_from_their_pages():
    rows = [
        _row(1, "b", "04/16/2025", SC, COMMITTEE),
        _row(2, "b", "04/16/2025-A", SC, INTRODUCED),
    ]
    assert search_projection.pick_current_docs(rows) == {"b": 1}
    assert search_projection.pick_current_docs(rows[::-1]) == {"b": 1}


def test_search_reads_the_newest_document_of_a_version_whatever_the_row_order():
    # two documents of one version with different headings: the newer one's text places it
    rows = [
        _row(1, "b", "04/16/2025", SC, COVER_SHEET),  # no heading: unplaced
        _row(2, "b", "04/16/2025", SC, INTRODUCED),
    ]
    assert search_projection.pick_current_docs(rows) == {"b": 2}
    assert search_projection.pick_current_docs(rows[::-1]) == {"b": 2}
    older_heading = [
        _row(1, "b", "04/16/2025", SC, INTRODUCED),
        _row(2, "b", "04/16/2025", SC, COVER_SHEET),
    ]
    assert search_projection.pick_current_docs(older_heading) == {}
    assert search_projection.pick_current_docs(older_heading[::-1]) == {}
