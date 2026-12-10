"""OPEN-1483: GET /ddp/bill-counts gives every session's bill count in one request. The numbers are compared with the
real GET /bills endpoint's own `total_items` (what the broker reads today, one call per session), never with a value
the new route computed itself. Uses the Alaska/Wyoming world of test_ddp_search plus the report/blank/petition items of
test_open519_bill_types_only, and the Nebraska/Ohio fixtures every test run holds.
"""
from api.db.models import LegislativeSession

from .conftest import TestingSessionLocal
from .test_ddp_search import api, world  # noqa: F401 (fixtures)
from .test_open519_bill_types_only import papers  # noqa: F401 (fixture)
from .test_open861_introduced_draft import DRAFT, drafts  # noqa: F401 (fixture)

URL = "/ddp/bill-counts"


def _listed(client, jurisdiction, session, **flags):
    """What the broker reads today: `total_items` of a one-row GET /bills page for one session."""
    body = client.get(
        "/bills",
        params={
            "jurisdiction": jurisdiction,
            "session": session,
            "per_page": 1,
            **flags,
        },
    ).json()
    return body["pagination"]["total_items"]


def _check_against_the_list(client, **flags):
    answer = client.get(URL, params=flags).json()
    assert answer["sessions"], "the fixture holds sessions"
    for row in answer["sessions"]:
        assert row["count"] == _listed(
            client, row["jurisdiction"], row["session"], **flags
        ), row
    assert answer["total"] == sum(r["count"] for r in answer["sessions"])
    return answer


def test_every_session_count_equals_the_bill_lists_total(papers, client):  # noqa: F811
    answer = _check_against_the_list(client)
    assert answer["total"] > 0


def test_bill_types_only_counts_what_the_list_counts_with_it(
    papers, client  # noqa: F811
):
    plain = _check_against_the_list(client)
    only = _check_against_the_list(client, bill_types_only="true")
    # the report and the petition of the fixture are left out, the blank label stays (OPEN-519)
    assert plain["total"] - only["total"] == 2


def test_exclude_introduced_drafts_flag_is_the_lists_flag(drafts, client):  # noqa: F811
    # OPEN-861/870: an introduced draft's own record is left out, as on the list; without the flag it is counted
    plain = _check_against_the_list(client)
    without = _check_against_the_list(client, exclude_introduced_drafts="true")
    assert DRAFT in {b["id"] for b in _all_ids(client)}
    assert plain["total"] - without["total"] == 1
    assert (
        _check_against_the_list(client, bill_types_only="true")["total"]
        == without["total"]
    )
    both = _check_against_the_list(
        client, bill_types_only="true", exclude_introduced_drafts="true"
    )
    assert both["total"] == without["total"]


def _all_ids(client):
    return client.get("/bills", params={"jurisdiction": "ak", "per_page": 50}).json()[
        "results"
    ]


def test_a_jurisdiction_count_is_the_sum_of_its_sessions(papers, client):  # noqa: F811
    answer = client.get(URL).json()
    for row in answer["jurisdictions"]:
        mine = [
            s["count"]
            for s in answer["sessions"]
            if s["jurisdiction"] == row["jurisdiction"]
        ]
        assert row["count"] == sum(mine)
    by_j = {r["jurisdiction"]: r["count"] for r in answer["jurisdictions"]}
    # the whole-jurisdiction count the broker reads (no session) is the same number
    for j, count in by_j.items():
        body = client.get("/bills", params={"jurisdiction": j, "per_page": 1}).json()
        assert body["pagination"]["total_items"] == count


def test_a_session_with_no_bills_is_listed_with_zero(papers, client):  # noqa: F811
    db = TestingSessionLocal()
    empty = LegislativeSession(
        id="00001483-0000-0000-0000-00000000000e",
        jurisdiction_id="ocd-jurisdiction/country:us/state:ak/government",
        identifier="2099",
        name="2099",
        start_date="2099-01-01",
        end_date="2099-12-31",
    )
    db.add(empty)
    db.commit()
    try:
        answer = client.get(URL).json()
        mine = [s for s in answer["sessions"] if s["session"] == "2099"]
        assert mine == [{"jurisdiction": "ak", "session": "2099", "count": 0}]
        assert _listed(client, "ak", "2099") == 0
        assert len(answer["sessions"]) == db.query(LegislativeSession).count()
    finally:
        db.delete(empty)
        db.commit()
        db.close()
