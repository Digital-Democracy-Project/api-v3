"""OPEN-1414: api-v3 reads each version's stage through core's state-aware version_stage() and labels core's new
STAGE_CURRENT_TEXT (OPEN-1407, openstates-core PR #258: Tennessee's "Current Version"). For every other state the answer
is what note_stage() gave before. Needs a core that has STAGE_CURRENT_TEXT."""

import json
import pathlib
import uuid
from contextlib import contextmanager

import pytest
from openstates.utils import version_ordering as core

from api import bills, search_projection
from api.db.models import Jurisdiction, LegislativeSession, Organization

from .conftest import TestingSessionLocal
from .test_bill_version_fields import _get, _temp_bill

TN = "Tennessee"
# What bills.STAGE_LABELS held before this change: the five stages and unknown.
OLD_LABELS = {
    core.STAGE_INTRODUCED: "introduced",
    core.STAGE_AMENDMENT: "amendment",
    core.STAGE_CHAMBER_PASSAGE: "chamber_passage",
    core.STAGE_FINAL_PASSAGE: "final_passage",
    core.STAGE_ENACTED: "enacted",
    core.STAGE_UNKNOWN: "unknown",
}
# Real version notes read on the Mac replica (openstates_rds_repl_20260911) on 2026-12-08: for each of the 41
# jurisdictions with bill versions, its 30 most frequent notes (all of Tennessee's: the 53 stored "Current Version").
REAL_NOTES = json.loads(
    (pathlib.Path(__file__).parent / "data" / "open1414_real_notes.json").read_text()
)


def _all_stage_constants():
    return {
        name: value
        for name, value in vars(core).items()
        if name.startswith("STAGE_") and isinstance(value, int)
    }


def test_every_core_stage_has_a_label_so_no_lookup_can_raise_keyerror():
    constants = _all_stage_constants()
    assert (
        core.STAGE_CURRENT_TEXT in constants.values()
    )  # a positive control: the new stage is there
    assert set(constants.values()) <= set(bills.STAGE_LABELS)
    assert bills.STAGE_LABELS[core.STAGE_CURRENT_TEXT] == "current_text"
    # the labels that existed keep their words (consumers match on them)
    assert {k: bills.STAGE_LABELS[k] for k in OLD_LABELS} == OLD_LABELS


def test_the_sample_covers_many_states_and_tennessee():
    assert len(REAL_NOTES) >= 40
    assert REAL_NOTES[TN] == ["Current Version"]
    assert sum(len(v) for v in REAL_NOTES.values()) > 900


def _label_before(note):
    return OLD_LABELS[core.note_stage(note)[0]]


def _label_after(state, note):
    return bills.STAGE_LABELS[core.version_stage(state, note)[0]]


@pytest.mark.parametrize("state", sorted(REAL_NOTES))
def test_every_real_note_reads_as_before_except_tennessees_current_version(state):
    for note in REAL_NOTES[state]:
        if (state, note) == (TN, "Current Version"):
            assert _label_before(note) == "unknown"
            assert _label_after(state, note) == "current_text"
        else:
            assert _label_after(state, note) == _label_before(note), (state, note)


def test_another_states_current_version_is_still_unknown():
    for state in REAL_NOTES:
        if state != TN:
            assert _label_after(state, "Current Version") == "unknown"


@contextmanager
def _state(name):
    """A jurisdiction, organization and session of its own for a temp bill (torn down after)."""
    code = name.lower().replace(" ", "")
    ids = (str(uuid.uuid4()), f"t1414-org-{code}")
    db = TestingSessionLocal()
    try:
        j = Jurisdiction(
            id=f"ocd-jurisdiction/country:us/state:t1414{code}/government",
            name=name,
            classification="state",
            division_id=f"ocd-division/country:us/state:t1414{code}",
        )
        db.add(j)
        db.add(
            Organization(
                id=ids[1], name=f"{name} House", classification="lower", jurisdiction=j
            )
        )
        db.add(
            LegislativeSession(id=ids[0], jurisdiction=j, identifier="115", name="115")
        )
        db.commit()
        yield ids
    finally:
        db.rollback()
        db.query(LegislativeSession).filter(LegislativeSession.id == ids[0]).delete()
        db.query(Organization).filter(Organization.id == ids[1]).delete()
        db.query(Jurisdiction).filter(Jurisdiction.id == j.id).delete()
        db.commit()
        db.close()


def _version(note, n):
    return (
        note,
        [(f"https://example.com/t1414-{n}.pdf", "application/pdf", f"text {n}")],
    )


def test_a_tennessee_bill_with_current_version_has_a_stage_and_is_placed_last(client):
    with _state(TN) as ids:
        with _temp_bill(
            "HB 1414",
            [
                _version("Amendment HA6032", 1),
                _version("Current Version", 2),
                _version("Amendment HA6031", 3),
            ],
            ids,
        ) as bill_id:
            versions = _get(client, bill_id)
    assert [
        (v["note"], v["version_stage"], v.get("version_ordinal")) for v in versions
    ] == [
        ("Amendment HA6031", "amendment", 0),
        ("Amendment HA6032", "amendment", 1),
        ("Current Version", "current_text", 2),
    ]
    current = versions[-1]
    assert current["archived_document_id"] is not None
    assert (
        current.get("archived_raw_text") is None
    )  # placed versions carry link-level text, not the unknown-only field
    assert current["is_full_text"] is True
    # api-v3 reads, never decides, the diff: nothing is a baseline for it or of it
    assert current.get("diff_baseline_id") is None
    assert all(v.get("diff_baseline_id") is None for v in versions)


def test_a_lone_tennessee_current_version_is_the_latest(client):
    with _state(TN) as ids:
        with _temp_bill("HB 1415", [_version("Current Version", 4)], ids) as bill_id:
            versions = _get(client, bill_id)
    assert [(v["version_stage"], v["version_ordinal"]) for v in versions] == [
        ("current_text", 0)
    ]


def test_the_same_bill_in_another_state_is_as_it_was(client):
    with _state("Kentucky") as ids:
        with _temp_bill(
            "HB 1416",
            [_version("Current Version", 5), _version("Introduced", 6)],
            ids,
        ) as bill_id:
            versions = _get(client, bill_id)
    # unknown first (in stored order), then the placed ones: the same shape as before this change
    assert [
        (v["note"], v["version_stage"], v.get("version_ordinal")) for v in versions
    ] == [
        ("Current Version", "unknown", None),
        ("Introduced", "introduced", 0),
    ]
    assert versions[0]["is_full_text"] is False


def _doc(i, bill, note, jurisdiction):
    return (i, bill, note, "", "text/html", 10, None, "HB 1", jurisdiction)


def test_search_picks_tennessees_current_version_as_the_current_text_and_no_one_elses():
    rows = [
        _doc(1, "tn-bill", "Current Version", TN),
        _doc(2, "ky-bill", "Current Version", "Kentucky"),
    ]
    assert search_projection.pick_current_docs(rows) == {"tn-bill": 1}
    rows = [
        _doc(3, "tn-bill", "Amendment HA6031", TN),
        _doc(4, "tn-bill", "Current Version", TN),
    ]
    assert search_projection.pick_current_docs(rows) == {
        "tn-bill": 4
    }  # sorts last, as on the bill page
    assert search_projection.pick_current_docs(rows[::-1]) == {"tn-bill": 4}
