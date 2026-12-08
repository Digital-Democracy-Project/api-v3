"""ddp_bill_search projection (OPEN-308, PLAN-enterprise-search.md §4.5.3 / §12 "Refresh").

Uses its own jurisdiction (Alaska, which conftest's shared fixtures do not touch) and removes every
row it creates, so it cannot change the counts other test modules assert on.
"""
import datetime as dt

import pytest
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from api import bills, search_projection as sp
from api.bill_version_flag import forget_check
from api.db.models import (
    Bill,
    BillAbstract,
    BillTitle,
    BillVersionDocument,
    Jurisdiction,
    LegislativeSession,
    Organization,
)
from .conftest import TestingSessionLocal, engine

AK = "ocd-jurisdiction/country:us/state:ak/government"
OTHER = "ocd-jurisdiction/country:us/state:zz/government"  # a second jurisdiction for lock tests
SESSIONS = {
    "ak": "00000308-0000-0000-0000-00000000000a",
    "zz": "00000308-0000-0000-0000-00000000000b",
}
T0 = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)


def _utc(**kw):
    return T0 + dt.timedelta(**kw)


@pytest.fixture
def world():
    """Two jurisdictions, one session and chamber each; torn down (children first) afterwards."""
    db = TestingSessionLocal()
    for jid, name, code in ((AK, "Alaska", "ak"), (OTHER, "Zed", "zz")):
        j = Jurisdiction(
            id=jid,
            name=name,
            classification="state",
            division_id=f"ocd-division/country:us/state:{code}",
        )
        db.add(j)
        db.add(
            Organization(
                id=f"org-{code}-lower",
                name=f"{name} House",
                classification="lower",
                jurisdiction=j,
            )
        )
        db.add(
            LegislativeSession(
                id=SESSIONS[code], jurisdiction=j, identifier="2026", name="2026"
            )
        )
    db.commit()
    yield db
    db.close()
    with engine.begin() as c:
        c.execute(text("DROP TABLE IF EXISTS ddp_bill_search"))
        for table in (
            "ddp_bill_version_document",
            "opencivicdata_billabstract",
            "opencivicdata_billtitle",
        ):
            c.execute(text(f"DELETE FROM {table} WHERE bill_id LIKE 'ocd-bill/t308-%'"))
        c.execute(
            text("DELETE FROM opencivicdata_bill WHERE id LIKE 'ocd-bill/t308-%'")
        )
        c.execute(
            text("DELETE FROM opencivicdata_legislativesession WHERE id IN (:a, :b)"),
            {"a": SESSIONS["ak"], "b": SESSIONS["zz"]},
        )
        c.execute(
            text(
                "DELETE FROM opencivicdata_organization WHERE id IN ('org-ak-lower', 'org-zz-lower')"
            )
        )
        c.execute(
            text("DELETE FROM opencivicdata_jurisdiction WHERE id IN (:a, :b)"),
            {"a": AK, "b": OTHER},
        )


def add_bill(
    db,
    n,
    *,
    code="ak",
    title="An Act Relating to Newts",
    identifier=None,
    subject=None,
    updated=None,
):
    b = Bill(
        id=f"ocd-bill/t308-{code}-{n}",
        identifier=identifier or f"HB {n}",
        title=title,
        legislative_session_id=SESSIONS[code],
        from_organization_id=f"org-{code}-lower",
        subject=subject or [],
        classification=["bill"],
        extras={},
        created_at=T0,
        updated_at=updated or T0,
        latest_action_date="2026-01-02",
        latest_action_description="Referred to committee",
    )
    db.add(b)
    db.commit()
    return b


def add_doc(
    db,
    bill,
    text_,
    *,
    note="Introduced",
    media="text/html",
    updated=None,
    is_error=False,
):
    d = BillVersionDocument(
        bill_id=bill.id,
        version_note=note,
        version_date="2026-01-01",
        source_url=f"https://x/{bill.id}/{note}/{media}",
        media_type=media,
        raw_text=text_,
        is_error=is_error,
        updated_at=updated or T0,
    )
    db.add(d)
    db.commit()
    return d


def refresh(jid=AK, **kw):
    with engine.connect() as conn:
        sp.ensure_schema(conn)
        return sp.refresh_batch(conn, jurisdiction_id=jid, **kw)


def rows(jid=AK):
    with engine.connect() as c:
        return c.execute(
            text(
                "SELECT bill_id, identifier_norm, chamber, title, source_updated_at FROM ddp_bill_search "
                "WHERE jurisdiction_id = :j ORDER BY bill_id"
            ),
            {"j": jid},
        ).fetchall()


def search_ids(query, config="english"):
    with engine.connect() as c:
        return [
            r[0]
            for r in c.execute(
                text(
                    f"SELECT bill_id FROM ddp_bill_search WHERE fts @@ plainto_tsquery('{config}', :q) ORDER BY bill_id"
                ),
                {"q": query},
            )
        ]


# --- schema ---------------------------------------------------------------------------------------


def test_ensure_schema_is_idempotent_and_creates_indexes(world):
    with engine.connect() as c:
        sp.ensure_schema(c)
        sp.ensure_schema(c)
        idx = {
            r[0]
            for r in c.execute(
                text(
                    "SELECT indexname FROM pg_indexes WHERE tablename='ddp_bill_search'"
                )
            )
        }
    assert sp.EXPECTED_INDEXES <= idx


def test_bill_list_order_index_is_made_once_by_its_own_call_and_never_by_ensure_schema(
    world,
):
    # OPEN-484: the newest-action index on the bill table. ensure_schema runs before every refresh, so it must
    # not make (or lock the bill table for) this index; the operator's `ensure` makes it, once.
    def index_def(c):
        return c.execute(
            text(
                "SELECT indexdef FROM pg_indexes "
                "WHERE tablename='opencivicdata_bill' AND indexname=:n"
            ),
            {"n": sp.BILL_LIST_ORDER_INDEX},
        ).scalar()

    with engine.connect() as c:
        with c.begin():
            c.execute(text(f"DROP INDEX IF EXISTS {sp.BILL_LIST_ORDER_INDEX}"))
        sp.ensure_schema(c)
        assert index_def(c) is None  # the refresh path does not create it
        assert sp.ensure_bill_list_order_index(c) is True
        assert "(latest_action_date DESC NULLS LAST, id)" in index_def(c)
        assert sp.ensure_bill_list_order_index(c) is False  # present: nothing run


def test_cli_ensure_makes_the_bill_list_index_only_when_asked(
    world, monkeypatch, capsys
):
    import api.db

    monkeypatch.setattr(api.db, "engine", engine)
    drop = f"DROP INDEX IF EXISTS {sp.BILL_LIST_ORDER_INDEX}"
    exists = (
        "SELECT count(*) FROM pg_indexes WHERE tablename='opencivicdata_bill' "
        f"AND indexname='{sp.BILL_LIST_ORDER_INDEX}'"
    )
    with engine.begin() as c:
        c.execute(text(drop))
    assert sp._cli(["ensure"]) == 0  # other deploys run a plain `ensure`
    assert "BILL LIST ENSURE" not in capsys.readouterr().out
    with engine.connect() as c:
        assert c.execute(text(exists)).scalar() == 0
    assert sp._cli(["ensure", "--bill-list-index"]) == 0
    assert f"{sp.BILL_LIST_ORDER_INDEX} created" in capsys.readouterr().out
    assert sp._cli(["ensure", "--bill-list-index"]) == 0
    assert f"{sp.BILL_LIST_ORDER_INDEX} already present" in capsys.readouterr().out
    with pytest.raises(SystemExit):  # not silently ignored on another command
        sp._cli(["refresh", "--bill-list-index", "--dry-run"])


def test_bill_list_index_gives_up_instead_of_queueing_behind_a_writer(world):
    # a writer holding the bill table: the CREATE INDEX must time out (and leave nothing behind), not wait,
    # while every later writer queues behind it
    exists = (
        "SELECT count(*) FROM pg_indexes WHERE tablename='opencivicdata_bill' "
        f"AND indexname='{sp.BILL_LIST_ORDER_INDEX}'"
    )
    with engine.begin() as c:
        c.execute(text(f"DROP INDEX IF EXISTS {sp.BILL_LIST_ORDER_INDEX}"))
    with engine.connect() as writer:
        with writer.begin():
            writer.execute(text("LOCK TABLE opencivicdata_bill IN ROW EXCLUSIVE MODE"))
            with engine.connect() as c:
                # the statement timeout only keeps a broken lock timeout from hanging the test: its message differs
                c.execute(text("SET statement_timeout = 3000"))
                with pytest.raises(OperationalError, match="lock timeout"):
                    sp.ensure_bill_list_order_index(c, lock_timeout_ms=200)
    with engine.connect() as c:
        assert c.execute(text(exists)).scalar() == 0
        # the writer is gone: it now goes through
        assert sp.ensure_bill_list_order_index(c) is True


def test_ensure_schema_rejects_missing_column_then_passes_once_restored(world):
    with engine.connect() as c:
        sp.ensure_schema(c)
    with engine.begin() as c:
        c.execute(
            text("ALTER TABLE ddp_bill_search DROP COLUMN latest_action_description")
        )
    with engine.connect() as c:
        # CREATE TABLE IF NOT EXISTS accepts the old table; the column check must not.
        with pytest.raises(RuntimeError, match="latest_action_description"):
            sp.ensure_schema(c)
    with engine.begin() as c:
        c.execute(
            text(
                "ALTER TABLE ddp_bill_search ADD COLUMN latest_action_description text"
            )
        )
    with engine.connect() as c:
        sp.ensure_schema(c)


def test_ensure_schema_rejects_wrong_fts_type(world):
    with engine.connect() as c:
        sp.ensure_schema(c)
    with engine.begin() as c:
        c.execute(text("DROP INDEX ddp_bill_search_fts_idx"))
        c.execute(text("ALTER TABLE ddp_bill_search DROP COLUMN fts"))
        c.execute(
            text(
                "ALTER TABLE ddp_bill_search ADD COLUMN fts text[] NOT NULL DEFAULT '{}'"
            )
        )  # an array can still take a GIN index
    with engine.connect() as c:
        with pytest.raises(RuntimeError, match="fts type"):
            sp.ensure_schema(c)


# --- refresh: what gets rebuilt ---------------------------------------------------------------------


def test_first_refresh_builds_rows_and_second_touches_nothing(world):
    add_bill(world, 1, identifier="HB 1-A")
    add_bill(world, 2)
    r1 = refresh()
    assert (r1["refreshed"], r1["busy"], r1["more"]) == (2, False, False)
    before = rows()
    assert [r.identifier_norm for r in before] == [
        "HB1A",
        "HB2",
    ]  # spaces and hyphens removed, upper-cased
    assert all(r.chamber == "lower" for r in before)
    with engine.connect() as c:
        stamp = c.execute(
            text("SELECT max(refreshed_at) FROM ddp_bill_search")
        ).scalar()
    r2 = refresh()
    assert r2["refreshed"] == 0
    with engine.connect() as c:
        assert (
            c.execute(text("SELECT max(refreshed_at) FROM ddp_bill_search")).scalar()
            == stamp
        )
        assert sp.stale_count(c, AK) == 0


def test_changed_bill_updated_at_refreshes_exactly_that_bill(world):
    b1, _ = add_bill(world, 1), add_bill(world, 2)
    refresh()
    b1.title = "An Act Relating to Salamanders"
    b1.updated_at = _utc(days=1)
    world.commit()
    assert refresh()["refreshed"] == 1
    assert search_ids("salamanders") == [b1.id]
    assert refresh()["refreshed"] == 0


def test_newer_or_new_document_refreshes_its_bill_and_adds_text(world):
    b1, _ = add_bill(world, 1), add_bill(world, 2)
    refresh()
    assert search_ids("scorpion") == []
    add_doc(
        world,
        b1,
        "AN ACT designating the scorpion as the state arachnid.",
        updated=_utc(days=1),
    )
    assert refresh()["refreshed"] == 1
    assert search_ids("scorpion") == [b1.id]


def test_document_flipped_to_error_refreshes_and_drops_its_text(world):
    b1 = add_bill(world, 1)
    d = add_doc(world, b1, "Text about scorpions.")
    assert refresh()["with_text"] == 1
    d.is_error = True
    d.updated_at = _utc(
        days=1
    )  # refresh-extraction writes updated_at on every document it corrects
    world.commit()
    assert refresh() == {
        "refreshed": 1,
        "with_text": 0,
        "orphans_removed": 0,
        "more": False,
        "busy": False,
    }
    assert search_ids("scorpions") == []


def test_full_marks_everything_stale_and_rebuilds_each_row_once(world):
    add_bill(world, 1)
    add_bill(world, 2)
    add_bill(world, 1, code="zz")
    refresh()
    refresh(OTHER)
    with engine.connect() as c:
        assert (
            sp.invalidate_all(c, AK) == 2
        )  # scoped: the other jurisdiction is not marked
        assert sp.stale_count(c, AK) == 2 and sp.stale_count(c, OTHER) == 0
    assert refresh()["refreshed"] == 2
    assert refresh()["refreshed"] == 0


def test_weights_and_sources_of_the_fts_column(world):
    b = add_bill(world, 1, title="Medicaid Expansion Act", subject=["Health"])
    world.add(BillAbstract(bill_id=b.id, abstract="Covers hospital financing", note=""))
    world.commit()
    add_doc(world, b, "The department shall administer telehealth waivers.")
    refresh()
    with engine.connect() as c:
        fts = c.execute(text("SELECT fts::text FROM ddp_bill_search")).scalar()
    assert "'medicaid':1A" in fts  # title
    assert (
        "'hospit':" in fts and "B" in fts.split("'hospit':")[1].split(" ")[0]
    )  # abstract
    assert (
        "'health':" in fts and "B" in fts.split("'health':")[1].split(" ")[0]
    )  # subject
    assert "C" in fts.split("'telehealth':")[1].split(" ")[0]  # archived text


def test_other_titles_are_projected_and_searchable_at_title_weight(world):
    """OPEN-457: `alt_titles` holds the bill's other titles, distinct, sorted, never the main title or an empty one;
    the full-text column gets them at the title weight; the title column itself is unchanged."""
    b = add_bill(world, 1, title="To provide for reconciliation")
    for title in (
        "One Big Beautiful Bill Act",
        "FEHB Protection Act",
        "One Big Beautiful Bill Act",
        "To provide for reconciliation",
        "",
    ):
        world.add(BillTitle(bill_id=b.id, title=title, note=""))
    world.commit()
    refresh()
    with engine.connect() as c:
        title, alt, fts = c.execute(
            text("SELECT title, alt_titles, fts::text FROM ddp_bill_search")
        ).one()
    assert title == "To provide for reconciliation"
    assert alt == "FEHB Protection Act\nOne Big Beautiful Bill Act"
    assert "'beauti':" in fts and "A" in fts.split("'beauti':")[1].split(" ")[0]
    assert search_ids("fehb protection") == [b.id]


def test_a_table_built_before_alt_titles_converges_and_a_change_of_other_titles_follows_the_bill(
    world,
):
    b = add_bill(world, 1, title="Plain title")
    refresh()
    with engine.begin() as c:
        c.execute(
            text("ALTER TABLE ddp_bill_search DROP COLUMN alt_titles")
        )  # drops its index too
    with engine.connect() as c:
        sp.ensure_schema(
            c
        )  # adds the column and the index back; raises if either is missing
    world.add(BillTitle(bill_id=b.id, title="A Nickname Act", note=""))
    world.query(Bill).filter(Bill.id == b.id).update(
        {"updated_at": _utc(days=1)}
    )  # the importer saves the bill
    world.commit()
    refresh()
    with engine.connect() as c:
        alt = c.execute(text("SELECT alt_titles FROM ddp_bill_search")).scalar()
    assert alt == "A Nickname Act"


def test_text_component_is_capped(world, monkeypatch):
    monkeypatch.setattr(sp, "TEXT_CAP_CHARS", 20)
    b = add_bill(world, 1)
    add_doc(world, b, "alpha bravo charlie delta echo foxtrot golf")
    refresh()
    assert search_ids("alpha") == [b.id]
    assert search_ids("golf") == []


# --- refresh: bounding, locking, orphans -------------------------------------------------------------


def test_tiny_statement_budget_still_drains(world, monkeypatch):
    monkeypatch.setattr(sp, "MAX_CHARS_PER_STATEMENT", 10)
    for n in range(1, 5):
        add_doc(world, add_bill(world, n), "x" * 100 + f" word{n}")
    total, calls = 0, 0
    while True:
        r = refresh(
            limit=3, time_budget_s=0
        )  # budget spent after the first statement, every call
        total += r["refreshed"]
        calls += 1
        assert calls < 20
        if not r["more"]:
            break
    assert total == 4 and calls >= 2
    assert refresh()["refreshed"] == 0


def test_limit_caps_each_statement_and_more_signals_continuation(world):
    for n in range(1, 6):
        add_bill(world, n)
    r = refresh(limit=2, time_budget_s=0)
    assert (r["refreshed"], r["more"]) == (2, True)
    assert r["orphans_removed"] == 0  # the sweep only runs once drained


def test_second_refresh_of_same_jurisdiction_is_busy_and_other_jurisdiction_proceeds(
    world,
):
    add_bill(world, 1)
    add_bill(world, 1, code="zz")
    with engine.connect() as held:
        with held.begin():
            assert held.execute(
                text("SELECT pg_try_advisory_lock(hashtext(:k))"),
                {"k": sp._lock_key(AK)},
            ).scalar()
        try:
            assert refresh(AK) == {
                "refreshed": 0,
                "with_text": 0,
                "orphans_removed": 0,
                "more": False,
                "busy": True,
            }
            assert rows(AK) == []  # did no work
            assert (
                refresh(OTHER)["refreshed"] == 1
            )  # a different jurisdiction holds a different lock
        finally:
            with held.begin():
                held.execute(
                    text("SELECT pg_advisory_unlock(hashtext(:k))"),
                    {"k": sp._lock_key(AK)},
                )
    assert refresh(AK)["refreshed"] == 1  # lock released by the failed/finished holder


def test_lock_is_released_after_a_failed_refresh(world, monkeypatch):
    add_bill(world, 1)
    monkeypatch.setattr(sp, "UPSERT_SQL", text("SELECT 1/0"))
    with pytest.raises(Exception):
        refresh()
    monkeypatch.undo()
    assert refresh()["refreshed"] == 1


def test_unscoped_refresh_skips_a_held_jurisdiction_and_does_the_rest(world):
    add_bill(world, 1)
    add_bill(world, 1, code="zz")
    with engine.connect() as held:
        with held.begin():
            assert held.execute(
                text("SELECT pg_try_advisory_lock(hashtext(:k))"),
                {"k": sp._lock_key(AK)},
            ).scalar()
        try:
            r = refresh(None)
            assert r["busy"] is True
            assert len(rows(OTHER)) == 1 and rows(AK) == []
            assert refresh(AK)["busy"] is True
        finally:
            with held.begin():
                held.execute(
                    text("SELECT pg_advisory_unlock(hashtext(:k))"),
                    {"k": sp._lock_key(AK)},
                )
    r = refresh(None)
    assert r["busy"] is False and len(rows(AK)) == 1


def test_orphan_left_by_replica_delete_is_removed_by_a_scoped_refresh_and_not_before(
    world,
):
    b1, b2 = add_bill(world, 1), add_bill(world, 2)
    refresh()
    other = add_bill(world, 1, code="zz")
    refresh(OTHER)
    # Logical-replication apply runs with session_replication_role = replica, which suppresses the
    # ON DELETE CASCADE, so the projection row survives its bill.
    with engine.begin() as c:
        c.execute(text("SET LOCAL session_replication_role = replica"))
        c.execute(text("DELETE FROM opencivicdata_bill WHERE id = :i"), {"i": b1.id})
        c.execute(text("DELETE FROM opencivicdata_bill WHERE id = :i"), {"i": other.id})
    assert {r.bill_id for r in rows(AK)} == {
        b1.id,
        b2.id,
    }  # still there: nothing swept it yet
    r = refresh(AK)
    assert r["orphans_removed"] == 1
    assert {r.bill_id for r in rows(AK)} == {b2.id}
    assert (
        len(rows(OTHER)) == 1
    )  # another jurisdiction's orphan is not this refresh's business
    assert refresh(OTHER)["orphans_removed"] == 1


def test_ordinary_delete_cascades(world):
    b = add_bill(world, 1)
    refresh()
    world.delete(b)
    world.commit()
    assert rows() == []


def test_document_written_mid_refresh_is_not_lost(world, monkeypatch):
    """A document committed between choosing documents and the upsert must leave the bill stale, not
    have its newer updated_at recorded as if it had been indexed."""
    b = add_bill(world, 1)
    add_doc(world, b, "original wombat text")
    real_pick = sp.pick_current_docs

    def pick_then_write(doc_rows):
        picks = real_pick(doc_rows)
        other = TestingSessionLocal()
        other.add(
            BillVersionDocument(
                bill_id=b.id,
                version_note="Enrolled",
                version_date="2026-02-01",
                source_url="https://x/late",
                media_type="text/html",
                raw_text="late scorpion text",
                is_error=False,
                updated_at=_utc(days=5),
            )
        )
        other.commit()
        other.close()
        return picks

    monkeypatch.setattr(sp, "pick_current_docs", pick_then_write)
    assert refresh()["refreshed"] == 1
    assert search_ids("scorpion") == []  # this pass indexed the state it read
    monkeypatch.setattr(sp, "pick_current_docs", real_pick)
    assert (
        refresh()["refreshed"] == 1
    )  # ...and the late document is still pending, not skipped
    assert search_ids("scorpion") == [b.id]
    assert refresh()["refreshed"] == 0


# --- pick_current_docs ----------------------------------------------------------------------------------


def _doc(i, bill, note, media="text/html", date=""):
    return (i, bill, note, date, media, 10)


def test_pick_current_docs_later_stage_wins_regardless_of_row_order():
    docs = [
        _doc(1, "b", "Enrolled"),
        _doc(2, "b", "Introduced"),
        _doc(3, "b", "Engrossed"),
    ]
    assert sp.pick_current_docs(docs) == {"b": 1}
    assert sp.pick_current_docs(list(reversed(docs))) == {"b": 1}


def test_pick_current_docs_orders_arizona_action_documents_by_document_number():
    """OPEN-368: tied "HOUSE - ..." versions resolve by the number in the PDF's URL; the HTML
    twin has none, so a version's number comes from all of its documents."""

    def az(i, note, doc_number, media="application/pdf"):
        url = (
            f"https://apps.azleg.gov/BillStatus/GetDocumentPdf/{doc_number}"
            if doc_number
            else "https://x.test/twin.html"
        )
        return (i, "b", note, "", media, 10, url)

    docs = [
        az(1, "HOUSE - Appropriations", 537720),
        az(2, "HOUSE - Appropriations", None, "text/html"),
        az(3, "HOUSE - Education", 537487),
        az(4, "HOUSE - Education", None, "text/html"),
    ]
    assert sp.pick_current_docs(docs) == {"b": 1}
    assert sp.pick_current_docs(docs[::-1]) == {"b": 1}


def test_pick_current_docs_orders_alabama_by_date_like_the_bill_page():
    """OPEN-577: core orders Alabama's versions by date first (OPEN-569). Search ranks with the
    jurisdiction's name, as the bill page does, so a substitute dated after Engrossed is the current
    document in Alabama, while a stage-first state still takes Engrossed. HB 315's notes and dates."""
    versions = [
        ("Introduced", "2026-01-22"),
        ("Engrossed", "2026-03-17"),
        ("Jefferson County Legislation 1st Substitute", "2026-04-02"),
    ]

    def rows(state):
        return [
            (
                i,
                "b",
                note,
                date,
                "application/pdf",
                10,
                f"https://x/{i}.pdf",
                "HB 315",
                state,
            )
            for i, (note, date) in enumerate(versions, start=1)
        ]

    def bill_page_latest(state):
        def key(version):
            return bills.version_sort_key(version[0], version[1], (), "lower", state)

        return versions.index(sorted(versions, key=key)[-1]) + 1

    for state in ("Alabama", "Ohio"):
        assert sp.pick_current_docs(rows(state)) == {"b": bill_page_latest(state)}
        assert sp.pick_current_docs(rows(state)[::-1]) == {"b": bill_page_latest(state)}
    assert bill_page_latest("Alabama") == 3  # the substitute
    assert bill_page_latest("Ohio") == 2  # Engrossed


def test_refresh_ranks_with_the_jurisdictions_name(world, monkeypatch):
    """OPEN-577: a real refresh hands version_sort_key the bill's jurisdiction name (DOCS_SQL's
    ninth column), the same argument the bill page passes."""
    db = TestingSessionLocal()
    b = add_bill(db, 577)
    add_doc(db, b, "newts and salamanders")
    db.close()
    seen = []

    def key(*args):
        seen.append(args)
        return real_key(*args)

    real_key = sp.version_sort_key
    monkeypatch.setattr(sp, "version_sort_key", key)
    refresh()
    assert seen
    assert {args[4] for args in seen} == {"Alaska"}


def test_pick_current_docs_places_arizona_engrossed_by_the_bills_origin_chamber():
    """OPEN-382: for a House bill the Senate Engrossed Version is the current one, for a Senate
    bill it is the House Engrossed Version, whatever order the rows arrive in."""

    def docs(identifier):
        url = "https://x.test/f.pdf"
        return [
            (
                1,
                "b",
                "House Engrossed Version",
                "",
                "application/pdf",
                10,
                url,
                identifier,
            ),
            (2, "b", "HOUSE - Education", "", "application/pdf", 10, url, identifier),
            (
                3,
                "b",
                "Senate Engrossed Version",
                "",
                "application/pdf",
                10,
                url,
                identifier,
            ),
            (
                4,
                "b",
                "SENATE - Natural Resources",
                "",
                "application/pdf",
                10,
                url,
                identifier,
            ),
        ]

    for rows in (docs("HB 2014"), docs("HB 2014")[::-1]):
        assert sp.pick_current_docs(rows) == {"b": 3}
    for rows in (docs("SB 1649"), docs("SB 1649")[::-1]):
        assert sp.pick_current_docs(rows) == {"b": 1}


def test_pick_current_docs_prefers_pdf_within_one_version():
    docs = [
        _doc(1, "b", "Introduced", "application/pdf"),
        _doc(2, "b", "Introduced", "text/html"),
    ]
    assert sp.pick_current_docs(docs) == {"b": 1}
    assert sp.pick_current_docs(docs[::-1]) == {"b": 1}


ODT = "application/vnd.oasis.opendocument.text"


def _doc_at(i, media, url, note="Printer's No. PN3751", bill="b"):
    return (i, bill, note, "", media, 10, url)


def test_pick_current_docs_prefers_opendocument_over_pdf_whatever_the_url_or_id_order():
    """OPEN-533: Pennsylvania's OpenDocument printing (struck-out words left out) wins over the
    PDF of the same version, as on the bill page, even when the PDF has the later URL and id."""
    docs = [
        _doc_at(1, ODT, "https://x.test/a-odt"),
        _doc_at(2, "application/pdf", "https://x.test/z-pdf"),
    ]
    assert sp.pick_current_docs(docs) == {"b": 1}
    assert sp.pick_current_docs(docs[::-1]) == {"b": 1}


def test_pick_current_docs_prefers_xml_over_opendocument_and_pdf():
    docs = [
        _doc_at(1, "text/xml", "https://x.test/a-xml"),
        _doc_at(2, ODT, "https://x.test/m-odt"),
        _doc_at(3, "application/pdf", "https://x.test/z-pdf"),
    ]
    assert sp.pick_current_docs(docs) == {"b": 1}
    assert sp.pick_current_docs(docs[::-1]) == {"b": 1}
    xml_and_pdf = [docs[0], docs[2]]
    assert sp.pick_current_docs(xml_and_pdf) == {"b": 1}
    assert sp.pick_current_docs(xml_and_pdf[::-1]) == {"b": 1}


def test_pick_current_docs_one_format_version_takes_the_last_url_as_the_bill_page_does():
    """A version with one format is unchanged by the media-type rule; two documents of that type
    resolve to the last URL, the row the bill page shows (OPEN-369), not the highest id."""
    assert sp.pick_current_docs(
        [_doc_at(7, "application/pdf", "https://x.test/p")]
    ) == {"b": 7}
    docs = [
        _doc_at(1, "application/pdf", "https://x.test/z-later"),
        _doc_at(2, "application/pdf", "https://x.test/a-earlier"),
    ]
    assert sp.pick_current_docs(docs) == {"b": 1}
    assert sp.pick_current_docs(docs[::-1]) == {"b": 1}


def test_pick_current_docs_still_takes_the_current_version_before_the_format():
    """The version comes first: an older version's XML never beats the current version's PDF."""
    docs = [
        _doc_at(1, "text/xml", "https://x.test/1", note="Printer's No. PN3586"),
        _doc_at(2, "application/pdf", "https://x.test/2", note="Printer's No. PN3751"),
    ]
    assert sp.pick_current_docs(docs) == {"b": 2}
    assert sp.pick_current_docs(docs[::-1]) == {"b": 2}


def test_search_and_bill_page_share_one_document_rule():
    """OPEN-533: no second ranking. Both import the same function."""
    from api import bills, document_choice

    assert sp.preferred_document is document_choice.preferred_document
    assert bills.preferred_document is document_choice.preferred_document


def test_struck_out_words_in_the_pdf_are_not_searchable_once_opendocument_exists(world):
    """OPEN-533, HB 2625 PN3751 shape: the PDF still carries the struck-out definition, the
    OpenDocument printing leaves it out. Search indexes the OpenDocument text."""
    b = add_bill(world, 1)
    add_doc(
        world, b, "precondition permission engage act racing", media="application/pdf"
    )
    add_doc(world, b, "racing license care horses", media=ODT)
    refresh()
    assert search_ids("precondition") == []
    assert search_ids("horses") == [b.id]


def test_xml_text_is_indexed_over_the_same_versions_pdf(world):
    b = add_bill(world, 1)
    add_doc(world, b, "pagenumber debris", media="application/pdf")
    add_doc(world, b, "clean xml wording", media="text/xml")
    refresh()
    assert search_ids("debris") == []
    assert search_ids("wording") == [b.id]


def test_whitespace_only_xml_does_not_take_the_place_of_the_pdf(world):
    """The bill page skips whitespace-only text (OPEN-365); search skips it too, so it indexes the
    PDF the bill page shows rather than a blank XML row."""
    b = add_bill(world, 1)
    add_doc(world, b, "pdfonly wording", media="application/pdf")
    add_doc(world, b, " \n\t ", media="text/xml")
    refresh()
    assert search_ids("pdfonly") == [b.id]


def test_pick_current_docs_ignores_unclassifiable_notes():
    assert sp.STAGE_UNKNOWN == sp.version_stage(None, "zzz unrecognised")[0]
    docs = [
        _doc(1, "only-unknown", "zzz unrecognised"),
        _doc(2, "mixed", "zzz unrecognised"),
        _doc(3, "mixed", "Introduced"),
    ]
    assert sp.pick_current_docs(docs) == {
        "mixed": 3
    }  # a bill with only unknown notes gets no text


def test_bill_with_only_unclassifiable_versions_is_indexed_without_text(world):
    b = add_bill(world, 1)
    add_doc(world, b, "mysterious wombat text", note="zzz unrecognised")
    r = refresh()
    assert (r["refreshed"], r["with_text"]) == (1, 0)
    assert search_ids("wombat") == []


def test_within_text_budget_always_takes_at_least_one(monkeypatch):
    monkeypatch.setattr(sp, "MAX_CHARS_PER_STATEMENT", 1_500_000)
    chars = {
        1: 3_000_000,
        2: 3_000_000,
        3: 10,
    }  # each document counts as at most TEXT_CAP_CHARS (1 M)
    picks = {"a": 1, "b": 2, "c": 3}
    assert sp._within_text_budget(["a", "b", "c"], picks, chars) == ["a"]
    assert sp._within_text_budget(["c", "a", "b"], picks, chars) == ["c", "a"]


# --- CLI ------------------------------------------------------------------------------------------------


def test_cli_ensure_refresh_dry_run_and_full(world, monkeypatch, capsys):
    import api.db

    monkeypatch.setattr(
        api.db, "engine", engine
    )  # the CLI resolves the engine at call time
    add_bill(world, 1)
    add_bill(world, 2)
    assert sp._cli(["ensure"]) == 0
    assert "ddp_bill_search present" in capsys.readouterr().out

    assert sp._cli(["refresh", "--jurisdiction", "AK", "--dry-run"]) == 0
    assert "would_refresh=2" in capsys.readouterr().out
    assert rows() == []  # dry run wrote nothing

    assert sp._cli(["refresh", "--jurisdiction", "ak"]) == 0
    out = capsys.readouterr().out
    assert "refreshed=2" in out and "mode=incremental" in out

    assert sp._cli(["refresh", "--jurisdiction", "ak"]) == 0
    assert "refreshed=0" in capsys.readouterr().out  # nothing changed: nothing touched

    assert sp._cli(["refresh", "--jurisdiction", "ak", "--full"]) == 0
    assert "refreshed=2" in capsys.readouterr().out


def test_cli_reports_busy_with_nonzero_exit(world, monkeypatch, capsys):
    import api.db

    monkeypatch.setattr(api.db, "engine", engine)
    add_bill(world, 1)
    with engine.connect() as held:
        with held.begin():
            held.execute(
                text("SELECT pg_try_advisory_lock(hashtext(:k))"),
                {"k": sp._lock_key(AK)},
            )
        try:
            assert sp._cli(["refresh", "--jurisdiction", "ak"]) == 1
        finally:
            with held.begin():
                held.execute(
                    text("SELECT pg_advisory_unlock(hashtext(:k))"),
                    {"k": sp._lock_key(AK)},
                )
    assert "another refresh holds the lock" in capsys.readouterr().out


# --- OPEN-422: the archiver's is_bill_version answer picks the indexed text ---------------------


def _flag_document(db, doc, value):
    db.query(BillVersionDocument).filter(BillVersionDocument.id == doc.id).update(
        {BillVersionDocument.is_bill_version: value}
    )
    db.commit()


def _bill_with_an_amendment_list(world, n):
    bill = add_bill(world, n)
    add_doc(world, bill, "AN ACT designating the scorpion as the state arachnid.")
    amendment = add_doc(
        world,
        bill,
        "Line 3, strike lizard, insert gecko.",
        note="Judiciary Subcommittee Amendment",
    )
    return bill, amendment


def test_an_amendment_list_flagged_not_a_version_is_not_the_indexed_text(world):
    bill, amendment = _bill_with_an_amendment_list(world, 1)
    _flag_document(world, amendment, False)
    refresh()
    assert search_ids("scorpion") == [bill.id]
    assert search_ids("lizard") == []


def test_an_amendment_list_not_decided_yet_is_still_the_indexed_text(world):
    bill, _ = _bill_with_an_amendment_list(world, 1)
    refresh()
    assert search_ids("lizard") == [bill.id]
    assert search_ids("scorpion") == []


def test_an_amendment_list_flagged_a_real_version_is_still_the_indexed_text(world):
    bill, amendment = _bill_with_an_amendment_list(world, 1)
    _flag_document(world, amendment, True)
    refresh()
    assert search_ids("lizard") == [bill.id]
    assert search_ids("scorpion") == []


def test_one_flagged_format_keeps_the_versions_other_formats_out_of_the_index(world):
    bill = add_bill(world, 1)
    add_doc(world, bill, "AN ACT designating the scorpion as the state arachnid.")
    flagged = add_doc(
        world, bill, "Line 3, strike lizard.", note="Judiciary Subcommittee Amendment"
    )
    add_doc(
        world,
        bill,
        "Line 3, strike lizard (pdf copy).",
        note="Judiciary Subcommittee Amendment",
        media="application/pdf",
    )
    _flag_document(world, flagged, False)
    refresh()
    assert search_ids("lizard") == []
    assert search_ids("scorpion") == [bill.id]


def test_a_database_without_the_column_still_refreshes_the_projection(world):
    bill, _ = _bill_with_an_amendment_list(world, 1)
    with engine.begin() as conn:
        conn.execute(
            text("ALTER TABLE ddp_bill_version_document DROP COLUMN is_bill_version")
        )
    forget_check()
    try:
        refresh()
        assert search_ids("lizard") == [bill.id]
    finally:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "ALTER TABLE ddp_bill_version_document "
                    "ADD COLUMN is_bill_version boolean"
                )
            )
        forget_check()
