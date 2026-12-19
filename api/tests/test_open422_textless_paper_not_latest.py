"""OPEN-422 follow-up: a paper the archiver flagged is_bill_version = False that has no usable text (a blank
committee amendment: stored document errored with 3 characters) does not take `latest` while an older
placed version has text. Newest place only: `previous` is untouched (Ramon, 2026-12-19). It stays in
`versions`, labelled unknown. A flag that is True, empty (not decided) or absent changes nothing.

Bills are created per test by test_bill_version_fields._temp_bill and removed again.
"""

from api.db.models import BillVersion, BillVersionDocument

from .conftest import TestingSessionLocal
from .test_bill_version_fields import _get, _temp_bill

INTRODUCED = "Introduced"
BLANK = "Zeta Subcommittee Amendment"
BLANK2 = "Yodel Subcommittee Amendment"
REAL_AMENDMENT = "Zzz Courts of Justice Substitute"
BODY = "AN ACT to amend the Code of Virginia relating to the budget. " * 5


def _with_text(note, url=None):
    return (
        note,
        [(url or f"https://example.com/{note}.pdf", "application/pdf", BODY + note)],
    )


def _no_document(note):
    return (note, [(f"https://example.com/{note}.pdf", "application/pdf", None)])


def _blank_document(bill_id, note, text="...", is_error=True, flag=False):
    """The archiver's row for a paper whose extraction failed: 3 characters, errored, flagged."""
    db = TestingSessionLocal()
    try:
        link = (
            db.query(BillVersion)
            .filter(BillVersion.bill_id == bill_id, BillVersion.note == note)
            .one()
            .links[0]
        )
        db.add(
            BillVersionDocument(
                bill_id=bill_id,
                version_note=note,
                version_date="",
                source_url=link.url,
                media_type=link.media_type,
                raw_text=text,
                is_error=is_error,
                is_bill_version=flag,
            )
        )
        db.commit()
    finally:
        db.close()


def _notes(versions):
    return [v["note"] for v in versions]


def test_blank_newest_amendment_does_not_take_latest(client):
    with _temp_bill(
        "HB 9431", [_with_text(INTRODUCED), _no_document(BLANK)]
    ) as bill_id:
        _blank_document(bill_id, BLANK)
        versions = _get(client, bill_id)
        # Kept in versions, listed first with the other unplaced ones; the Introduced is versions[-1].
        assert _notes(versions) == [BLANK, INTRODUCED]
        assert versions[0]["version_stage"] == "unknown"
        assert "version_ordinal" not in versions[0]
        assert versions[-1]["version_stage"] == "introduced"
        assert versions[-1]["links"][0]["raw_text"].endswith(INTRODUCED)


def test_an_undecided_blank_version_is_not_demoted(client):
    """No stored document and so no flag (not decided yet): behaves as before, the version stays latest."""
    with _temp_bill(
        "HB 9432", [_with_text(INTRODUCED), _no_document(BLANK)]
    ) as bill_id:
        assert _notes(_get(client, bill_id)) == [INTRODUCED, BLANK]


def test_a_later_amendment_with_real_text_still_wins_latest(client):
    versions = [_with_text(INTRODUCED), _no_document(BLANK), _with_text(REAL_AMENDMENT)]
    with _temp_bill("HB 9433", versions) as bill_id:
        _blank_document(bill_id, BLANK)
        result = _get(client, bill_id)
        assert result[-1]["note"] == REAL_AMENDMENT
        assert result[-1]["links"][0]["raw_text"].endswith(REAL_AMENDMENT)


def test_a_blank_newest_that_is_a_bill_version_is_not_demoted(client):
    with _temp_bill(
        "HB 9434", [_with_text(INTRODUCED), _no_document(BLANK)]
    ) as bill_id:
        _blank_document(bill_id, BLANK, flag=True)
        result = _get(client, bill_id)
        assert _notes(result) == [INTRODUCED, BLANK]
        assert result[-1]["version_stage"] == "amendment"


def test_nothing_better_when_the_older_version_is_textless_too(client):
    with _temp_bill(
        "HB 9435", [_no_document(INTRODUCED), _no_document(BLANK)]
    ) as bill_id:
        _blank_document(bill_id, BLANK)
        assert _notes(_get(client, bill_id)) == [INTRODUCED, BLANK]


def test_nothing_changes_when_the_older_version_with_text_is_unplaced(client):
    """The only older version with text has a note the classifier cannot place: not a better latest."""
    unplaced = "Zzzz Unclassifiable Paper"
    with _temp_bill("HB 9436", [_with_text(unplaced), _no_document(BLANK)]) as bill_id:
        _blank_document(bill_id, BLANK)
        result = _get(client, bill_id)
        assert result[-1]["note"] == BLANK
        assert result[-1]["version_stage"] == "amendment"


def test_previous_is_the_version_before_the_real_latest(client):
    """Introduced, a real amendment, then a blank paper on top: latest is the real amendment."""
    versions = [
        _with_text(INTRODUCED),
        _with_text("Courts Committee Substitute"),
        _no_document(BLANK),
    ]
    with _temp_bill("HB 9437", versions) as bill_id:
        _blank_document(bill_id, BLANK)
        result = _get(client, bill_id)
        assert _notes(result) == [BLANK, INTRODUCED, "Courts Committee Substitute"]
        assert result[-1]["version_ordinal"] == 1
        assert result[-2]["note"] == INTRODUCED


def test_two_blank_papers_on_top_are_both_skipped(client):
    versions = [_with_text(INTRODUCED), _no_document(BLANK), _no_document(BLANK2)]
    with _temp_bill("HB 9438", versions) as bill_id:
        _blank_document(bill_id, BLANK)
        _blank_document(bill_id, BLANK2, text="  \n ", is_error=False)
        result = _get(client, bill_id)
        assert result[-1]["note"] == INTRODUCED
        assert {v["note"] for v in result[:-1]} == {BLANK, BLANK2}


def test_a_flagged_false_paper_with_a_non_amendment_stage_is_skipped_too(client):
    """The flag alone decides, whatever the stage the note reads as (here an enacted-stage name)."""
    enrolled = "Enrolled"
    with _temp_bill(
        "HB 9439", [_with_text(INTRODUCED), _no_document(enrolled)]
    ) as bill_id:
        _blank_document(bill_id, enrolled)
        result = _get(client, bill_id)
        assert _notes(result) == [enrolled, INTRODUCED]
        assert result[0]["version_stage"] == "unknown"


def test_an_unflagged_blank_version_of_another_stage_is_not_demoted(client):
    """No flag and not amendment-class: a real stage whose text is missing stays latest."""
    with _temp_bill(
        "HB 9440", [_with_text(INTRODUCED), _no_document("Enrolled")]
    ) as bill_id:
        assert _notes(_get(client, bill_id)) == [INTRODUCED, "Enrolled"]


def test_a_paper_with_usable_text_in_another_format_is_not_demoted(client):
    """One format errored and flagged False, another format of the same version has real text (flag
    True): the version has usable text, so it keeps latest."""
    blank_pdf = "https://example.com/b.pdf"
    versions = [
        _with_text(INTRODUCED),
        (
            BLANK,
            [
                (blank_pdf, "application/pdf", None),
                ("https://example.com/b.html", "text/html", BODY + BLANK),
            ],
        ),
    ]
    with _temp_bill("HB 9441", versions) as bill_id:
        db = TestingSessionLocal()
        try:
            db.add(
                BillVersionDocument(
                    bill_id=bill_id,
                    version_note=BLANK,
                    version_date="",
                    source_url=blank_pdf,
                    media_type="application/pdf",
                    raw_text="...",
                    is_error=True,
                    is_bill_version=False,
                )
            )
            db.commit()
        finally:
            db.close()
        assert _notes(_get(client, bill_id)) == [INTRODUCED, BLANK]


def test_a_blank_paper_between_two_real_versions_stays_previous(client):
    """Introduced (text), a blank flagged paper, then a real later version: only `latest` is ever
    changed (Ramon: newest only), so the paper stays `previous`, placed and numbered as before."""
    versions = [
        _with_text(INTRODUCED),
        _no_document("Courts Committee Amendment"),
        _with_text("Enrolled"),
    ]
    with _temp_bill("HB 9442", versions) as bill_id:
        _blank_document(bill_id, "Courts Committee Amendment")
        result = _get(client, bill_id)
        assert _notes(result) == [INTRODUCED, "Courts Committee Amendment", "Enrolled"]
        assert [v["version_stage"] for v in result] == [
            "introduced",
            "amendment",
            "final_passage",
        ]
        assert [v["version_ordinal"] for v in result] == [0, 1, 2]


def test_only_the_newest_blank_paper_is_skipped_an_older_one_stays_previous(client):
    versions = [
        _with_text(INTRODUCED),
        _no_document("Aaa Committee Amendment"),
        _with_text("Courts Committee Substitute"),
        _no_document(BLANK),
    ]
    with _temp_bill("HB 9443", versions) as bill_id:
        _blank_document(bill_id, "Aaa Committee Amendment")
        _blank_document(bill_id, BLANK)
        result = _get(client, bill_id)
        assert result[0]["note"] == BLANK
        assert result[0]["version_stage"] == "unknown"
        assert [v["note"] for v in result[1:]] == [
            INTRODUCED,
            "Aaa Committee Amendment",
            "Courts Committee Substitute",
        ]
        assert result[-1]["version_stage"] == "amendment"
