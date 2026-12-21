"""OPEN-1788: GET /ddp/legbot/latest-versions, LegBot's bulk "latest version per bill" read (SYNC-281). It must never
disagree with the bill detail, so the main test compares every bill of the session with the detail; the controlled
shapes (OPEN-422's textless paper, an unplaced-only bill, the changelog flag) reuse the OPEN-422 test's builders.
"""
import datetime
import uuid

from api.db.models import Bill, BillVersionDocument

from .conftest import TestingSessionLocal
from .test_bill_version_fields import _get, _temp_bill
from .test_open422_textless_paper_not_latest import (
    BLANK,
    INTRODUCED,
    REAL_AMENDMENT,
    _blank_document,
    _no_document,
    _with_text,
)

ROUTE = "/ddp/legbot/latest-versions"
PARAMS = {"jurisdiction": "oh", "session": "2021"}
UNPLACED = "Zzzz Unclassifiable Paper"


def _pages(client, limit=500, **params):
    """Every page of the route: (list of bills in page order, the pages)."""
    bills, pages, after = [], [], None
    while True:
        query = {**PARAMS, "limit": limit, **params}
        if after:
            query["after"] = after
        page = client.get(ROUTE, params=query).json()
        pages.append(page)
        assert len(pages) < 3000, "the cursor never advances"
        bills += page["results"]
        after = page["next_after"]
        if not after:
            return bills, pages


def _row(client, bare_id, **params):
    bills, _ = _pages(client, **params)
    return next(b for b in bills if b["ocd_bill_id"] == bare_id)


def _expected_from_detail(client, bill_id):
    """What the detail endpoint says, reduced to the route's fields."""
    versions = _get(client, bill_id)
    placed = [v for v in versions if v.get("version_ordinal") is not None]
    out = {
        "classified_versions": len(placed),
        "changelog_possible": any(
            v.get("diff_from_previous_version") for v in placed[1:]
        ),
        "unplaced_only": bool(versions) and not placed,
        "latest_version": None,
    }
    if placed:
        v = placed[-1]
        out["latest_version"] = {
            "note": v["note"],
            "date": v.get("version_date"),
            "version_stage": v["version_stage"],
            "version_ordinal": v["version_ordinal"],
            "archived_document_id": v.get("archived_document_id"),
            "archived_updated_at": v.get("archived_updated_at"),
        }
    return out


def _same_as_detail(client, row):
    expected = _expected_from_detail(client, "ocd-bill/" + row["ocd_bill_id"])
    latest = row["latest_version"]
    if latest is not None:
        latest = {k: v for k, v in latest.items() if k != "text_chars"}
        if (
            latest["archived_updated_at"] is not None
        ):  # the route and the detail format the stamp alike
            assert expected["latest_version"]["archived_updated_at"] is not None
    got = {
        k: row[k]
        for k in ("classified_versions", "changelog_possible", "unplaced_only")
    }
    got["latest_version"] = latest
    assert got == expected, row["identifier"]


def _set_diff(bill_id, note, diff="@@ -1 +1 @@"):
    db = TestingSessionLocal()
    try:
        db.query(BillVersionDocument).filter(
            BillVersionDocument.bill_id == bill_id,
            BillVersionDocument.version_note == note,
        ).update({"diff_from_previous_version": diff})
        db.commit()
    finally:
        db.close()


def test_every_bill_of_the_session_equals_the_bill_detail(client):
    bills, _ = _pages(client)
    assert len(bills) >= 6  # the Ohio fixtures include the multi-version archived bills
    assert any(b["classified_versions"] > 1 for b in bills)
    for row in bills:
        _same_as_detail(client, row)


def test_controlled_shapes_equal_the_bill_detail(client):
    shapes = {
        "HB 9801": [_with_text(INTRODUCED), _no_document(BLANK)],
        "HB 9802": [
            _with_text(INTRODUCED),
            _no_document(BLANK),
            _with_text(REAL_AMENDMENT),
        ],
        "HB 9803": [_with_text(UNPLACED), _no_document(BLANK)],
        "HB 9804": [_with_text(UNPLACED)],
    }
    made = {}
    try:
        for identifier, versions in shapes.items():
            ctx = _temp_bill(identifier, versions)
            made[identifier] = (ctx, ctx.__enter__())
        _blank_document(made["HB 9801"][1], BLANK)
        _blank_document(made["HB 9802"][1], BLANK)
        _blank_document(made["HB 9803"][1], BLANK)
        bills, _ = _pages(client)
        by_identifier = {b["identifier"]: b for b in bills}
        for identifier in shapes:
            _same_as_detail(client, by_identifier[identifier])
        # OPEN-422: the blank flagged paper never takes latest; a later real amendment does
        assert by_identifier["HB 9801"]["latest_version"]["note"] == INTRODUCED
        assert by_identifier["HB 9802"]["latest_version"]["note"] == REAL_AMENDMENT
        assert by_identifier["HB 9801"]["latest_version"]["text_chars"] > 0
    finally:
        for ctx, _ in made.values():
            ctx.__exit__(None, None, None)


def test_a_bill_with_no_placed_version_is_listed_flagged_not_dropped(client):
    with _temp_bill("HB 9811", [_with_text(UNPLACED)]) as bill_id:
        bare = bill_id.removeprefix("ocd-bill/")
        row = _row(client, bare)
        assert row["unplaced_only"] is True
        assert row["latest_version"] is None
        assert row["classified_versions"] == 0
        assert row["changelog_possible"] is False


def test_unplaced_only_returns_just_those_bills(client):
    with _temp_bill("HB 9821", [_with_text(UNPLACED)]) as unplaced_id, _temp_bill(
        "HB 9822", [_with_text(INTRODUCED)]
    ):
        bills, pages = _pages(client, unplaced_only="true")
        assert [b["identifier"] for b in bills] == ["HB 9821"]
        assert bills[0]["ocd_bill_id"] == unplaced_id.removeprefix("ocd-bill/")
        # the total still counts every bill, so a caller can see what the filter left out
        everything, _ = _pages(client)
        assert pages[0]["session_bill_count"] == len(everything)
        # a small page can be empty and still have more
        small, small_pages = _pages(client, limit=1, unplaced_only="true")
        assert [b["identifier"] for b in small] == ["HB 9821"]
        assert any(not p["results"] and p["next_after"] for p in small_pages)


def test_changelog_possible_is_kept_when_the_newest_paper_is_not_a_version(client):
    """The newest paper is a blank not-a-version; the transition Introduced -> Zzz amendment has a diff."""
    with _temp_bill(
        "HB 9831",
        [_with_text(INTRODUCED), _with_text(REAL_AMENDMENT), _no_document(BLANK)],
    ) as bill_id:
        _blank_document(bill_id, BLANK)
        bare = bill_id.removeprefix("ocd-bill/")
        assert _row(client, bare)["changelog_possible"] is False
        _set_diff(bill_id, REAL_AMENDMENT)
        row = _row(client, bare)
        assert row["changelog_possible"] is True
        assert row["latest_version"]["note"] == REAL_AMENDMENT
        _same_as_detail(client, row)
        # a diff on the oldest version is no transition
        _set_diff(bill_id, REAL_AMENDMENT, None)
        _set_diff(bill_id, INTRODUCED)
        assert _row(client, bare)["changelog_possible"] is False


def _add_bills(count):
    """`count` version-less bills in the Ohio 2021 session, in one insert: NJ-sized paging data."""
    db = TestingSessionLocal()
    try:
        template = db.query(Bill).filter(Bill.identifier == "HB 9106").one()
        now = datetime.datetime.utcnow()
        ids = [f"ocd-bill/{uuid.uuid4()}" for _ in range(count)]
        db.bulk_insert_mappings(
            Bill,
            [
                dict(
                    id=bill_id,
                    identifier=f"HB {20000 + n}",
                    title="Bulk bill",
                    legislative_session_id=template.legislative_session_id,
                    from_organization_id=template.from_organization_id,
                    subject=[],
                    classification=["bill"],
                    extras={},
                    created_at=now,
                    updated_at=now,
                    latest_action_date="2026-01-01",
                )
                for n, bill_id in enumerate(ids)
            ],
        )
        db.commit()
        return ids
    finally:
        db.close()


def _remove_bills(ids):
    db = TestingSessionLocal()
    try:
        db.query(Bill).filter(Bill.id.in_(ids)).delete(synchronize_session=False)
        db.commit()
    finally:
        db.close()


def test_paging_a_whole_big_session_skips_and_repeats_nothing_and_reconciles(client):
    ids = _add_bills(1300)
    try:
        everything = {b["ocd_bill_id"] for b in _pages(client, limit=500)[0]}
        assert len(everything) >= 1300
        for limit in (500, 137):
            bills, pages = _pages(client, limit=limit)
            seen = [b["ocd_bill_id"] for b in bills]
            assert len(seen) == len(set(seen)), limit  # no repeats
            assert set(seen) == everything, limit  # no skips
            assert seen == sorted(seen, key=lambda i: "ocd-bill/" + i)  # keyset order
            totals = {p["session_bill_count"] for p in pages}
            assert totals == {len(seen)}, limit  # the sum of the pages is the count
            assert all(len(p["results"]) <= limit for p in pages)
            assert pages[-1]["next_after"] is None
            assert all(p["next_after"] for p in pages[:-1])
    finally:
        _remove_bills(ids)


def test_the_page_walk_equals_itself_with_one_bill_pages_on_a_small_session(client):
    whole, _ = _pages(client)
    ones, pages = _pages(client, limit=1)
    assert [b["ocd_bill_id"] for b in ones] == [b["ocd_bill_id"] for b in whole]
    assert len(pages) == len(whole)
    # a count that is an exact multiple of the page size needs no empty last request
    exact, exact_pages = _pages(client, limit=len(whole))
    assert len(exact_pages) == 1 and exact_pages[0]["next_after"] is None
    assert len(exact) == len(whole)


def test_filters_and_limits(client):
    assert client.get(ROUTE, params={**PARAMS, "limit": 501}).status_code == 422
    assert (
        client.get(ROUTE, params={"jurisdiction": "oh"}).status_code == 422
    )  # session is required
    assert client.get(ROUTE, params={**PARAMS, "jurisdiction": "zz"}).status_code == 400
    empty = client.get(ROUTE, params={**PARAMS, "session": "1999"}).json()
    assert empty == {"results": [], "session_bill_count": 0, "next_after": None}
    page = client.get(ROUTE, params=PARAMS).json()
    assert "raw_text" not in str(page) and "archived_raw_text" not in str(page)


def test_a_latest_version_with_no_archived_document_is_listed_with_null_document(
    client,
):
    """pm-review: an undecided newest paper with no stored document stays latest (OPEN-422 only demotes a flagged
    one); the route answers with a null document id and 0 characters, not an error."""
    with _temp_bill(
        "HB 9841", [_with_text(INTRODUCED), _no_document(BLANK)]
    ) as bill_id:
        row = _row(client, bill_id.removeprefix("ocd-bill/"))
        assert row["latest_version"]["note"] == BLANK
        assert row["latest_version"]["archived_document_id"] is None
        assert row["latest_version"]["archived_updated_at"] is None
        assert row["latest_version"]["text_chars"] == 0
        _same_as_detail(client, row)
