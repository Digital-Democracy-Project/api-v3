"""OPEN-311: archived_document_id, version_stage, version_ordinal and archived_raw_text on
bill versions (single-bill detail with include=versions only). The fixture bills HB 9101-9106
come from fixtures.create_test_bills_with_archived_versions; bills that need shapes those
don't cover are created per-test by _temp_bill and removed again, so no other test sees them.
"""

import datetime
import uuid
from contextlib import contextmanager

import pytest

from api.db.models import Bill, BillVersion, BillVersionDocument, BillVersionLink
from openstates.utils.version_ordering import (
    STAGE_AMENDMENT,
    STAGE_CHAMBER_PASSAGE,
    STAGE_ENACTED,
    STAGE_FINAL_PASSAGE,
    STAGE_INTRODUCED,
    STAGE_UNKNOWN,
    note_stage,
)

from .conftest import TestingSessionLocal

NEW_FIELDS = (
    "archived_document_id",
    "version_stage",
    "version_ordinal",
    "archived_raw_text",
)


def _doc_id(bill_identifier, source_url):
    db = TestingSessionLocal()
    try:
        row = (
            db.query(BillVersionDocument)
            .join(Bill, Bill.id == BillVersionDocument.bill_id)
            .filter(
                Bill.identifier == bill_identifier,
                BillVersionDocument.source_url == source_url,
            )
            .one()
        )
        return row.id
    finally:
        db.close()


@contextmanager
def _temp_bill(identifier, versions, session_and_organization=None):
    """Create an Ohio 2021 bill. `versions` is a list of (note, [(url, media_type, raw_text)]);
    a link whose raw_text is None gets no archived document. Deleted again on exit.
    `session_and_organization` (legislative session id, organization id) puts the bill elsewhere
    (OPEN-1414: another state), the caller owning those rows."""
    db = TestingSessionLocal()
    template = db.query(Bill).filter(Bill.identifier == "HB 9106").one()
    session_id, organization_id = session_and_organization or (
        template.legislative_session_id,
        template.from_organization_id,
    )
    bill_id = f"ocd-bill/{uuid.uuid4()}"
    try:
        bill = Bill(
            id=bill_id,
            identifier=identifier,
            title="Temp bill",
            legislative_session_id=session_id,
            from_organization_id=organization_id,
            subject=[],
            classification=["bill"],
            extras={},
            created_at=datetime.datetime.utcnow(),
            updated_at=datetime.datetime.utcnow(),
            latest_action_date="2026-01-01",
        )
        db.add(bill)
        for note, links in versions:
            version = BillVersion(bill=bill, note=note, date="", classification="")
            for url, media_type, raw_text in links:
                db.add(BillVersionLink(version=version, url=url, media_type=media_type))
                if raw_text is not None:
                    db.add(
                        BillVersionDocument(
                            bill=bill,
                            version_note=note,
                            version_date="",
                            source_url=url,
                            media_type=media_type,
                            raw_text=raw_text,
                            is_error=False,
                        )
                    )
        db.commit()
        yield bill_id
    finally:
        db.rollback()
        db.query(BillVersionDocument).filter(
            BillVersionDocument.bill_id == bill_id
        ).delete()
        db.query(BillVersionLink).filter(
            BillVersionLink.version_id.in_(
                db.query(BillVersion.id).filter(BillVersion.bill_id == bill_id)
            )
        ).delete(synchronize_session=False)
        db.query(BillVersion).filter(BillVersion.bill_id == bill_id).delete()
        db.query(Bill).filter(Bill.id == bill_id).delete()
        db.commit()
        db.close()


def _get(client, bill_id):
    response = client.get(f"/bills/{bill_id}?include=versions")
    assert response.status_code == 200
    return response.json()["versions"]


def test_multi_version_bill_ids_stages_and_ordinals(client):
    """HB 9105: fixture rows are inserted out of order, so the returned order is the
    classifier's; ids must be the archived rows' own, stages the note_stage labels, and
    ordinals 0..n-1 in the returned order."""
    versions = client.get("/bills/oh/2021/HB 9105?include=versions").json()["versions"]
    assert [v["note"] for v in versions] == [
        "Introduced",
        "Committee Substitute",
        "Enrolled",
    ]
    assert [v["version_stage"] for v in versions] == [
        "introduced",
        "amendment",
        "final_passage",
    ]
    assert [v["version_ordinal"] for v in versions] == [0, 1, 2]
    expected = {
        "Introduced": "hb9105-introduced.pdf",
        "Committee Substitute": "hb9105-committee-substitute.pdf",
        "Enrolled": "hb9105-enrolled.pdf",
    }
    for version in versions:
        url = "https://example.com/" + expected[version["note"]]
        assert version["archived_document_id"] == _doc_id("HB 9105", url)
        # Classifiable versions never carry the unknown-stage text field.
        assert "archived_raw_text" not in version
    assert len({v["archived_document_id"] for v in versions}) == 3


def test_every_stage_label(client):
    with _temp_bill(
        "HB 9201",
        [
            (
                "Public Act 12",
                [("https://example.com/t1-act.pdf", "application/pdf", "act")],
            ),
            (
                "Enrolled",
                [("https://example.com/t1-enr.pdf", "application/pdf", "enr")],
            ),
            (
                "Engrossed",
                [("https://example.com/t1-eng.pdf", "application/pdf", "eng")],
            ),
            (
                "Committee Substitute",
                [("https://example.com/t1-cs.pdf", "application/pdf", "cs")],
            ),
            (
                "Introduced",
                [("https://example.com/t1-int.pdf", "application/pdf", "int")],
            ),
        ],
    ) as bill_id:
        versions = _get(client, bill_id)
    assert [
        (v["note"], v["version_stage"], v["version_ordinal"]) for v in versions
    ] == [
        ("Introduced", "introduced", 0),
        ("Committee Substitute", "amendment", 1),
        ("Engrossed", "chamber_passage", 2),
        ("Enrolled", "final_passage", 3),
        ("Public Act 12", "enacted", 4),
    ]


def test_same_stage_versions_are_ordered_by_date_and_numbered(client):
    """HB 9103 has Filed (2025-12-01) and Introduced (2026-01-01), both stage introduced,
    plus an unarchived Committee Substitute: ordinals follow the returned order and the
    unarchived version has a null id."""
    versions = client.get("/bills/oh/2021/HB 9103?include=versions").json()["versions"]
    assert [v["note"] for v in versions] == [
        "Filed",
        "Introduced",
        "Committee Substitute",
    ]
    assert [v["version_ordinal"] for v in versions] == [0, 1, 2]
    assert [v["version_stage"] for v in versions] == [
        "introduced",
        "introduced",
        "amendment",
    ]
    assert versions[0]["archived_document_id"] == _doc_id(
        "HB 9103", "https://example.com/hb9103-filed.pdf"
    )
    assert versions[1]["archived_document_id"] == _doc_id(
        "HB 9103", "https://example.com/hb9103-introduced.pdf"
    )
    assert "archived_document_id" not in versions[2]


def test_pdf_row_preferred_over_html_for_archived_document_id(client):
    versions = client.get("/bills/oh/2021/HB 9101?include=versions").json()["versions"]
    assert len(versions) == 1
    pdf_id = _doc_id("HB 9101", "https://example.com/hb9101.pdf")
    html_id = _doc_id("HB 9101", "https://example.com/hb9101.html")
    assert pdf_id != html_id
    assert versions[0]["archived_document_id"] == pdf_id
    assert versions[0]["version_stage"] == "introduced"
    assert versions[0]["version_ordinal"] == 0


def test_xml_row_preferred_over_pdf_and_html(client):
    """OPEN-317: XML text wins regardless of which row was archived first or last, and the
    link-level raw_text follows the chosen row."""
    with _temp_bill(
        "HB 9206",
        [
            (
                "Introduced",
                [
                    ("https://example.com/t6.xml", "text/xml", "xml text"),
                    ("https://example.com/t6.pdf", "application/pdf", "pdf text"),
                    ("https://example.com/t6.html", "text/html", "html text"),
                ],
            ),
            (
                "Enrolled",
                [
                    ("https://example.com/t6e.pdf", "application/pdf", "pdf enr"),
                    ("https://example.com/t6e.xml", "text/xml", "xml enr"),
                ],
            ),
        ],
    ) as bill_id:
        versions = _get(client, bill_id)
        introduced_id = _doc_id("HB 9206", "https://example.com/t6.xml")
        enrolled_id = _doc_id("HB 9206", "https://example.com/t6e.xml")
    introduced, enrolled = versions
    assert introduced["archived_document_id"] == introduced_id
    assert enrolled["archived_document_id"] == enrolled_id
    raw = {
        link["url"]: link.get("raw_text")
        for v in versions
        for link in v["links"]
        if link.get("raw_text")
    }
    assert raw == {
        "https://example.com/t6.xml": "xml text",
        "https://example.com/t6e.xml": "xml enr",
    }


def test_same_media_type_rows_resolve_to_the_last_url_every_time(client):
    """OPEN-317, changed by OPEN-369: two archived PDFs for one version. The one with the last
    URL wins, every time, not whichever the database happens to return (it used to be the lowest
    id)."""
    with _temp_bill(
        "HB 9207",
        [
            (
                "Introduced",
                [
                    # a is created first, so it has the lowest id; b has the last URL.
                    ("https://example.com/t7-a.pdf", "application/pdf", "first"),
                    ("https://example.com/t7-b.pdf", "application/pdf", "second"),
                ],
            )
        ],
    ) as bill_id:
        first = _get(client, bill_id)[0]["archived_document_id"]
        again = _get(client, bill_id)[0]["archived_document_id"]
        last_url = _doc_id("HB 9207", "https://example.com/t7-b.pdf")
    assert first == again == last_url


def test_the_last_document_by_url_wins_among_same_type_documents(client):
    """OPEN-369: a version with several printings of one media type. The archiver keeps the last
    one by URL as the next version's diff baseline, so that is the one api-v3 offers; the lowest
    id used to win, which is the first created here."""
    with _temp_bill(
        "HB 9209",
        [
            (
                "Introduced",
                [
                    # Created in this order, so the first has the lowest id.
                    ("https://example.com/t9-int-b.pdf", "application/pdf", "second"),
                    ("https://example.com/t9-int-a.pdf", "application/pdf", "first"),
                    ("https://example.com/t9-int-c.pdf", "application/pdf", "third"),
                ],
            ),
            (
                "Enrolled",
                [("https://example.com/t9-enr.pdf", "application/pdf", "enrolled")],
            ),
        ],
    ) as bill_id:
        versions = _get(client, bill_id)
        expected_id = _doc_id("HB 9209", "https://example.com/t9-int-c.pdf")
    introduced = next(v for v in versions if v["note"] == "Introduced")
    assert introduced["archived_document_id"] == expected_id
    texts = {link["url"]: link.get("raw_text") for link in introduced["links"]}
    assert texts["https://example.com/t9-int-c.pdf"] == "third"
    assert texts["https://example.com/t9-int-a.pdf"] is None
    assert texts["https://example.com/t9-int-b.pdf"] is None


def test_the_url_order_is_pythons_not_the_databases(client):
    """OPEN-369: the archiver sorts links with Python's string comparison, so uppercase sorts
    before lowercase ("Z" < "a"). A database collation can say the opposite. The picker must agree
    with the archiver, so the last by Python order here is the lowercase one."""
    with _temp_bill(
        "HB 9210",
        [
            (
                "Introduced",
                [
                    ("https://example.com/t10-a.pdf", "application/pdf", "lower"),
                    ("https://example.com/t10-Z.pdf", "application/pdf", "upper"),
                ],
            )
        ],
    ) as bill_id:
        chosen = _get(client, bill_id)[0]["archived_document_id"]
        lower = _doc_id("HB 9210", "https://example.com/t10-a.pdf")
    assert chosen == lower


def test_diff_follows_the_chosen_xml_row(client):
    with _temp_bill(
        "HB 9208",
        [
            (
                "Introduced",
                [("https://example.com/t8-int.xml", "text/xml", "intro text")],
            ),
            (
                "Enrolled",
                [
                    ("https://example.com/t8-enr.pdf", "application/pdf", "enr pdf"),
                    ("https://example.com/t8-enr.xml", "text/xml", "enr xml"),
                ],
            ),
        ],
    ) as bill_id:
        db = TestingSessionLocal()
        try:
            rows = (
                db.query(BillVersionDocument)
                .filter(BillVersionDocument.bill_id == bill_id)
                .all()
            )
            for row in rows:
                row.diff_from_previous_version = f"diff for {row.media_type}"
            db.commit()
        finally:
            db.close()
        enrolled = _get(client, bill_id)[1]
    assert enrolled["diff_from_previous_version"] == "diff for text/xml"


def test_html_only_version_uses_the_html_row(client):
    with _temp_bill(
        "HB 9202",
        [("Introduced", [("https://example.com/t2.html", "text/html", "html text")])],
    ) as bill_id:
        versions = _get(client, bill_id)
        expected_id = _doc_id("HB 9202", "https://example.com/t2.html")
    assert versions[0]["archived_document_id"] == expected_id


def test_version_without_archived_row_has_no_id_but_keeps_stage(client):
    versions = client.get("/bills/oh/2021/HB 9102?include=versions").json()["versions"]
    assert len(versions) == 1
    assert "archived_document_id" not in versions[0]  # null, dropped by exclude_none
    assert versions[0]["version_stage"] == "introduced"
    assert versions[0]["version_ordinal"] == 0
    assert "archived_raw_text" not in versions[0]


def test_unknown_stage_version_exposes_id_and_text_but_no_link_text_or_diff(client):
    """HB 9106: the middle, unclassifiable version is first in the array (SYNC-16 reorder),
    has stage unknown, no ordinal, its own id and archived text -- and still no link-level
    raw_text or diff. The classifiable pair keeps ordinals 0 and 1 and the unchanged
    versions[-1]/[-2] behaviour."""
    versions = client.get("/bills/oh/2021/HB 9106?include=versions").json()["versions"]
    assert [v["note"] for v in versions] == [
        "Some Never-Before-Seen Document Type",
        "Introduced",
        "Enrolled",
    ]
    unknown, introduced, enrolled = versions

    assert unknown["version_stage"] == "unknown"
    assert "version_ordinal" not in unknown
    assert unknown["archived_document_id"] == _doc_id(
        "HB 9106", "https://example.com/hb9106-mystery.pdf"
    )
    assert unknown["archived_raw_text"] == "AN ACT relating to newts (mystery version)."
    assert "raw_text" not in unknown["links"][0]
    assert "diff_from_previous_version" not in unknown

    assert [introduced["version_ordinal"], enrolled["version_ordinal"]] == [0, 1]
    assert [introduced["version_stage"], enrolled["version_stage"]] == [
        "introduced",
        "final_passage",
    ]
    assert enrolled["archived_document_id"] == _doc_id(
        "HB 9106", "https://example.com/hb9106-enrolled.pdf"
    )
    # Lineage untouched: latest/previous are still the classifiable pair, and the diff skips
    # the unknown version.
    assert versions[-1]["note"] == "Enrolled"
    assert versions[-2]["note"] == "Introduced"
    assert "Some Never-Before-Seen" not in enrolled["diff_from_previous_version"]
    assert (
        enrolled["links"][0]["raw_text"]
        == "AN ACT relating to newts (enrolled version)."
    )


def test_unknown_stage_without_archived_row_has_stage_but_no_id_or_text(client):
    with _temp_bill(
        "HB 9203",
        [
            (
                "Introduced",
                [("https://example.com/t3-int.pdf", "application/pdf", "int")],
            ),
            (
                "Strange Thing",
                [("https://example.com/t3-x.pdf", "application/pdf", None)],
            ),
        ],
    ) as bill_id:
        versions = _get(client, bill_id)
    unknown = versions[0]
    assert unknown["note"] == "Strange Thing"
    assert unknown["version_stage"] == "unknown"
    for field in ("archived_document_id", "archived_raw_text", "version_ordinal"):
        assert field not in unknown
    assert versions[1]["version_ordinal"] == 0


def test_unknown_stage_prefers_pdf_text(client):
    with _temp_bill(
        "HB 9204",
        [
            (
                "Strange Thing",
                [
                    ("https://example.com/t4.html", "text/html", "html copy"),
                    ("https://example.com/t4.pdf", "application/pdf", "pdf copy"),
                ],
            ),
            (
                "Introduced",
                [("https://example.com/t4-int.pdf", "application/pdf", "int")],
            ),
        ],
    ) as bill_id:
        versions = _get(client, bill_id)
        expected_id = _doc_id("HB 9204", "https://example.com/t4.pdf")
    unknown = versions[0]
    assert unknown["archived_raw_text"] == "pdf copy"
    assert unknown["archived_document_id"] == expected_id
    assert all("raw_text" not in link for link in unknown["links"])


def test_washington_resolution_families_are_ordered_and_classified(client):
    """OPEN-373: a Washington resolution's versions, created out of order. Before the stage rule
    the introduced "Joint Memorial" was unknown-stage: no diff, and listed first in its original
    relative order. api-v3's copy of the ordering must agree with the archiver's."""
    notes = [
        "Joint Memorial",
        "Substitute Joint Memorial",
        "Engrossed Substitute Joint Memorial",
    ]
    with _temp_bill(
        "SJM 9211",
        [
            (note, [(f"https://example.com/t11-{i}.pdf", "application/pdf", note)])
            for i, note in reversed(list(enumerate(notes)))
        ],
    ) as bill_id:
        versions = _get(client, bill_id)
    assert [v["note"] for v in versions] == notes
    assert [v["version_ordinal"] for v in versions] == [0, 1, 2]
    assert [v["version_stage"] for v in versions] == [
        "introduced",
        "amendment",
        "amendment",
    ]


@pytest.mark.parametrize(
    "note",
    ["Resolution", "Joint Memorial", "Joint Resolution", "Concurrent Resolution"],
)
def test_the_four_washington_notes_are_introduced(note):
    assert note_stage(note) == (STAGE_INTRODUCED, 0.0)


@pytest.mark.parametrize(
    "note",
    [
        "Resolutions",
        "Joint Resolution 1",
        "Senate Resolution",
        "House Resolution",
        "Resolution of the Senate",
        "Memorial",
    ],
)
def test_the_washington_resolution_rule_stays_exact(note):
    assert note_stage(note)[0] == STAGE_UNKNOWN


def test_a_whitespace_only_pdf_does_not_beat_the_html_text(client):
    """OPEN-365: an image-only PDF extracts to whitespace. The PDF preference used to pick it,
    so the version's real HTML text was never offered. 126 Arizona versions have this shape."""
    blank_pdf = "\n \n\x0c\n"
    with _temp_bill(
        "HB 9207",
        [
            (
                "Introduced",
                [("https://example.com/t7-int.pdf", "application/pdf", "int text")],
            ),
            (
                "Enrolled",
                [
                    ("https://example.com/t7-enr.pdf", "application/pdf", blank_pdf),
                    ("https://example.com/t7-enr.html", "text/html", "enrolled text"),
                ],
            ),
        ],
    ) as bill_id:
        versions = _get(client, bill_id)
        html_id = _doc_id("HB 9207", "https://example.com/t7-enr.html")
    enrolled = next(v for v in versions if v["note"] == "Enrolled")
    assert enrolled["archived_document_id"] == html_id
    texts = {link["url"]: link.get("raw_text") for link in enrolled["links"]}
    assert texts["https://example.com/t7-enr.html"] == "enrolled text"
    pdf = next(v for v in enrolled["links"] if v["media_type"] == "application/pdf")
    assert "raw_text" not in pdf


def test_a_version_whose_only_text_is_whitespace_has_no_archived_text(client):
    with _temp_bill(
        "HB 9208",
        [
            (
                "Introduced",
                [("https://example.com/t8-int.pdf", "application/pdf", "int text")],
            ),
            (
                "Enrolled",
                [("https://example.com/t8-enr.pdf", "application/pdf", "  \n ")],
            ),
        ],
    ) as bill_id:
        versions = _get(client, bill_id)
    enrolled = next(v for v in versions if v["note"] == "Enrolled")
    assert enrolled.get("archived_document_id") is None
    assert all("raw_text" not in link for link in enrolled["links"])


def test_utah_stamped_amended_versions_are_ordered_by_date_and_hour(client):
    """OPEN-361: a real Utah bill's three stamped "Amended" versions, created out of order.
    By their file timestamps the order is Jan, Feb, Mar; their last numbers (108, 713, 587)
    used to rank them Jan, Mar, Feb. api-v3's copy of the ordering must agree with the
    archiver's, so this array is the order the archiver diffed them in."""
    jan = "Amended 1/27/2026 11:01:108"
    feb = "Amended 2/9/2026 11:02:713"
    mar = "Amended 3/3/2026 19:03:587"
    with _temp_bill(
        "HB 9205",
        [
            (note, [(f"https://example.com/t5-{i}.pdf", "application/pdf", note)])
            for i, note in enumerate((mar, jan, feb))
        ],
    ) as bill_id:
        versions = _get(client, bill_id)
    assert [v["note"] for v in versions] == [jan, feb, mar]
    assert [v["version_ordinal"] for v in versions] == [0, 1, 2]


def test_north_carolina_editions_ratified_and_session_law_are_ordered_and_classified(
    client,
):
    """OPEN-366: a real NC bill's versions, created out of order. Before the stage rules these
    were all unknown-stage: no diff, and listed first in their original relative order.
    api-v3's copy of the ordering must agree with the archiver's."""
    notes = ["Filed", "Edition 1", "Edition 2", "Edition 10", "Ratified", "SL 2025-14"]
    with _temp_bill(
        "HB 9206",
        [
            (note, [(f"https://example.com/t6-{i}.pdf", "application/pdf", note)])
            for i, note in reversed(list(enumerate(notes)))
        ],
    ) as bill_id:
        versions = _get(client, bill_id)
    assert [v["note"] for v in versions] == notes
    assert [v["version_ordinal"] for v in versions] == list(range(len(notes)))
    assert [v["version_stage"] for v in versions] == [
        "introduced",
        "amendment",
        "amendment",
        "amendment",
        "final_passage",
        "enacted",
    ]


@pytest.mark.parametrize(
    "note",
    [
        # Near-misses of the three North Carolina shapes stay unknown, exactly as in
        # openstates-core (so the copy never claims another state's notes).
        "Edition",
        "Edition 0",
        "Edition 2 Revised",
        "Ratified Bill",
        "SL 2025",
        "SL 2025-14 Corrected",
    ],
)
def test_north_carolina_stage_rules_stay_exact(note):
    assert note_stage(note)[0] == STAGE_UNKNOWN


@pytest.mark.parametrize(
    ("note", "expected_stage"),
    [
        # OPEN-482: Pennsylvania, Nebraska and Louisiana version names, copied from
        # openstates-core (real notes from the production replica, 2026-11-03).
        ("Printer's No. PN1422", STAGE_AMENDMENT),
        ("Slip Law", STAGE_ENACTED),
        ("Final Reading", STAGE_FINAL_PASSAGE),
        ("von Gillern AM1020", STAGE_AMENDMENT),
        ("McKinney FA134", STAGE_AMENDMENT),
        ("HB519 Act 303", STAGE_ENACTED),
        ("SB40 Act", STAGE_ENACTED),
    ],
)
def test_pennsylvania_nebraska_louisiana_stage_rules(note, expected_stage):
    assert note_stage(note)[0] == expected_stage


@pytest.mark.parametrize(
    "note",
    [
        "Printer's No. PN",
        "Slip Law Copy",
        "AM1020",
        "Senate Floor Bureau Note, #3797, Miller, G., Adopted",
        "HB519 Acts",
    ],
)
def test_pennsylvania_nebraska_louisiana_stage_rules_stay_exact(note):
    assert note_stage(note)[0] == STAGE_UNKNOWN


def test_nebraska_amendment_ordinal_is_the_last_amendment_number():
    assert note_stage("von Gillern AM1020") == (STAGE_AMENDMENT, 1020.0)
    assert note_stage("Spivey AM1738 Spivey FA924") == (STAGE_AMENDMENT, 924.0)
    assert note_stage("Executive Board AM2028 Conrad AM2266 Conrad AM2267") == (
        STAGE_AMENDMENT,
        2267.0,
    )
    assert note_stage("Printer's No. PN0130") == (STAGE_AMENDMENT, 130.0)
    assert note_stage("Final Reading") == (STAGE_FINAL_PASSAGE, 0.5)


def test_louisiana_versions_are_ordered_by_name_not_storage_order(client):
    """OPEN-510: SB 217's real notes, created in the reversed order the ticket found. Louisiana
    versions have no date, and Engrossed / Reengrossed / Re-Reengrossed used to tie, so the
    latest and previous versions came out in storage order. api-v3's copy of the ordering must
    agree with the archiver's."""
    notes = [
        "SB217 Original",
        "SB217 Engrossed",
        "SB217 Reengrossed",
        "SB217 Re-Reengrossed",
        "SB217 Enrolled",
        "SB217 Act",
    ]
    with _temp_bill(
        "SB 9510",
        [
            (note, [(f"https://example.com/t510-{i}.pdf", "application/pdf", note)])
            for i, note in reversed(list(enumerate(notes)))
        ],
    ) as bill_id:
        versions = _get(client, bill_id)
    assert [v["note"] for v in versions] == notes
    assert [v["version_ordinal"] for v in versions] == list(range(len(notes)))


@pytest.mark.parametrize(
    ("note", "expected"),
    [
        ("SB217 Engrossed", (STAGE_CHAMBER_PASSAGE, 0.0)),
        ("SB217 Reengrossed", (STAGE_CHAMBER_PASSAGE, 1.0)),
        ("HB519 Re-Reengrossed", (STAGE_CHAMBER_PASSAGE, 2.0)),
        # exact shapes, as in openstates-core: Virginia's bare note and near misses keep the
        # generic rule's rank
        ("Reengrossed", (STAGE_CHAMBER_PASSAGE, 0.0)),
        ("SB 217 Reengrossed", (STAGE_CHAMBER_PASSAGE, 0.0)),
        ("SB217 Reengrossed Copy", (STAGE_CHAMBER_PASSAGE, 0.0)),
        ("Senate Engrossed Version", (STAGE_CHAMBER_PASSAGE, 0.0)),
    ],
)
def test_louisiana_engrossment_ranks(note, expected):
    assert note_stage(note) == expected


def test_bill_with_only_unknown_versions_still_gets_unknown_fields(client):
    """Review fix: the unknown-stage enrichment must not depend on a classifiable version
    existing. Link-level raw_text and diff stay absent."""
    with _temp_bill(
        "HB 9205",
        [
            (
                "Strange Thing",
                [("https://example.com/t5.pdf", "application/pdf", "text")],
            ),
            ("Odd Thing", [("https://example.com/t5b.pdf", "application/pdf", None)]),
        ],
    ) as bill_id:
        versions = _get(client, bill_id)
        expected_id = _doc_id("HB 9205", "https://example.com/t5.pdf")
    by_note = {v["note"]: v for v in versions}
    strange, odd = by_note["Strange Thing"], by_note["Odd Thing"]
    assert strange["version_stage"] == "unknown"
    assert strange["archived_document_id"] == expected_id
    assert strange["archived_raw_text"] == "text"
    assert "raw_text" not in strange["links"][0]
    assert "version_ordinal" not in strange
    assert odd["version_stage"] == "unknown"
    assert "archived_document_id" not in odd
    assert "archived_raw_text" not in odd


def test_list_endpoint_never_exposes_new_fields(client):
    for identifier in ("HB 9101", "HB 9105", "HB 9106"):
        results = client.get(
            f"/bills?jurisdiction=oh&session=2021&identifier={identifier}&include=versions"
        ).json()["results"]
        assert len(results) == 1
        for version in results[0]["versions"]:
            for field in NEW_FIELDS:
                assert field not in version


def test_detail_without_include_versions_has_no_versions_or_new_fields(client):
    body = client.get("/bills/oh/2021/HB 9105").json()
    assert "versions" not in body
    body = client.get("/bills/oh/2021/HB 9105?include=documents").json()
    assert "versions" not in body


def test_bill_without_archives_in_other_jurisdiction_is_unchanged(client):
    """Nebraska bills have versions but nothing archived: classifiable versions get a stage
    and ordinal, never an id or text."""
    ne_bill_id = client.get("/bills?jurisdiction=ne&session=2020").json()["results"][0][
        "id"
    ]
    for version in _get(client, ne_bill_id):
        assert "archived_document_id" not in version
        assert "archived_raw_text" not in version
        assert "diff_from_previous_version" not in version


# OPEN-368: Arizona's "HOUSE - ..." / "SENATE - ..." action documents tie on stage; the site's
# document number in the link URL orders them.
def _az(doc_id):
    return f"https://apps.azleg.gov/BillStatus/GetDocumentPdf/{doc_id}"


def test_arizona_action_versions_are_ordered_by_document_number(client):
    # stored higher-number-first; the api must still list the lower number first
    with _temp_bill(
        "HB 9368",
        [
            (
                "Introduced Version",
                [("https://x.test/intro.pdf", "application/pdf", "a")],
            ),
            ("HOUSE - Appropriations", [(_az(537720), "application/pdf", "c")]),
            ("HOUSE - Education", [(_az(537487), "application/pdf", "b")]),
        ],
    ) as bill_id:
        versions = _get(client, bill_id)
    assert [v["note"] for v in versions] == [
        "Introduced Version",
        "HOUSE - Education",
        "HOUSE - Appropriations",
    ]


def test_versions_without_a_document_number_keep_their_order(client):
    with _temp_bill(
        "HB 9369",
        [
            ("Introduced", [("https://x.test/a.pdf", "application/pdf", "a")]),
            ("Enrolled", [("https://x.test/c.pdf", "application/pdf", "c")]),
        ],
    ) as bill_id:
        versions = _get(client, bill_id)
    assert [v["note"] for v in versions] == ["Introduced", "Enrolled"]


# OPEN-382: Arizona's Engrossed Versions are placed among its action documents by the bill's
# origin chamber (from its identifier).
def _az_versions():
    return [
        ("Introduced Version", [("https://x.test/i.pdf", "application/pdf", "a")]),
        (
            "Senate Engrossed Version",
            [("https://x.test/s.pdf", "application/pdf", "e")],
        ),
        ("SENATE - Natural Resources", [(_az(540756), "application/pdf", "d")]),
        ("House Engrossed Version", [("https://x.test/h.pdf", "application/pdf", "c")]),
        ("HOUSE - Education", [(_az(537487), "application/pdf", "b")]),
    ]


def test_arizona_house_bill_places_engrossed_versions_by_origin_chamber(client):
    with _temp_bill("HB 9382", _az_versions()) as bill_id:
        versions = _get(client, bill_id)
    assert [v["note"] for v in versions] == [
        "Introduced Version",
        "HOUSE - Education",
        "House Engrossed Version",
        "SENATE - Natural Resources",
        "Senate Engrossed Version",
    ]


def test_arizona_senate_bill_mirrors_it(client):
    with _temp_bill("SB 9382", _az_versions()) as bill_id:
        versions = _get(client, bill_id)
    assert [v["note"] for v in versions] == [
        "Introduced Version",
        "SENATE - Natural Resources",
        "Senate Engrossed Version",
        "HOUSE - Education",
        "House Engrossed Version",
    ]


def test_opendocument_row_preferred_over_pdf_and_html(client):
    """OPEN-516: Pennsylvania's text comes from its OpenDocument printing (struck-out words left
    out), while the PDF archived for the same version before that change stays stored. The
    OpenDocument row must win over the PDF, whichever URL sorts last, and XML still wins over it."""
    odt = "application/vnd.oasis.opendocument.text"
    with _temp_bill(
        "HB 9216",
        [
            (
                "Printer's No. PN3586",
                [
                    (
                        "https://example.com/PDF/PN3586",
                        "application/pdf",
                        "pdf with struck",
                    ),
                    ("https://example.com/DOC/PN3586", odt, "odt text"),
                    ("https://example.com/HTM/PN3586", "text/html", "html text"),
                ],
            ),
            (
                "Printer's No. PN3751",
                [
                    ("https://example.com/DOC/PN3751", odt, "odt struck removed"),
                    ("https://example.com/PDF/PN3751", "application/pdf", None),
                    ("https://example.com/XML/PN3751", "text/xml", "xml text"),
                ],
            ),
        ],
    ) as bill_id:
        versions = _get(client, bill_id)
        first_id = _doc_id("HB 9216", "https://example.com/DOC/PN3586")
        second_id = _doc_id("HB 9216", "https://example.com/XML/PN3751")
    first, second = versions
    assert first["archived_document_id"] == first_id
    assert second["archived_document_id"] == second_id
    raw = {
        link["url"]: link.get("raw_text")
        for v in versions
        for link in v["links"]
        if link.get("raw_text")
    }
    assert raw == {
        "https://example.com/DOC/PN3586": "odt text",
        "https://example.com/XML/PN3751": "xml text",
    }
