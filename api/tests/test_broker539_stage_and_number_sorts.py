"""NEXT-257 / BROKER-539: the stage sorts (`stage_asc`, `stage_desc`) and the bill-number sorts (`bill_number_asc`,
`bill_number_desc`) on GET /bills.

The stage sorts read the stored stage_number (1 Introduced ... 6 Signed into law). A bill the stage fill has not
reached AND Failed / Vetoed (stage_number is NULL for them by design) come after every numbered stage in BOTH
directions. The bill-number sorts order by the letter prefix, then every run of digits as a whole number, then the full
identifier; an identifier with no letter prefix sorts last in both directions. None of these four is served by an
index, so, like the other non-latest-action orders, they need a jurisdiction or q (the same 400 as before).
"""
import re

import pytest

from .test_broker539_bill_stage import _add_bill, _delete_bill

GUARD = "either 'jurisdiction' or 'q' required"
# the identifiers the issue names (real shapes: HB 2 / HB 10 / HB 100, SB 1, HJR 3, HCR 5, H 4001, S 10220, a letter
# suffix HB 2A, a hyphen suffix SB 1-A), D.C.'s term-serial style (B 26-0130) and Iowa's digits-first form (1022YH)
NUMBERS = [
    "HB 2",
    "HB 10",
    "HB 100",
    "HB 2A",
    "SB 1",
    "SB 1-A",
    "SB 1A",
    "HJR 3",
    "HCR 5",
    "H 4001",
    "S 10220",
    "B 26-0130",
    "B 26-0029",
    "1022YH",
]


def _key(identifier):
    """The same rule written the other way round, in Python (code points = COLLATE "C"): prefix, digit runs as whole
    numbers, identifier. Returns (prefix, runs, identifier); prefix is None when there is no letter prefix."""
    m = re.match(r"[A-Za-z]+", identifier)
    runs = tuple(int(n) for n in re.findall(r"[0-9]+", identifier))
    return (m.group(0) if m else None, runs, identifier)


def _expected(rows, descending):
    """rows: [(identifier, id)]. Prefix-less identifiers last in both directions; ties end on id (ascending)."""
    with_prefix = [r for r in rows if _key(r[0])[0] is not None]
    without = [r for r in rows if _key(r[0])[0] is None]

    def order(group):
        group = sorted(group, key=lambda r: r[1])
        return sorted(group, key=lambda r: _key(r[0]), reverse=descending)

    return order(with_prefix) + order(without)


@pytest.fixture
def twins():
    """Four bills with the SAME identifier (only Bill.id can order them: the last tie-break) and two whose prefixes
    differ only by case ('AC' and 'Ab': by code point 'AC' comes first; the database's default en_US collation puts
    'Ab' first, so a missing COLLATE "C" would change the order)."""
    ids = [_add_bill("HB 7") for _ in range(4)] + [_add_bill("Ab 1"), _add_bill("AC 1")]
    yield ids
    for bill_id in ids:
        _delete_bill(bill_id)


@pytest.fixture
def numbered():
    ids = {n: _add_bill(n) for n in NUMBERS}
    yield ids
    for bill_id in ids.values():
        _delete_bill(bill_id)


def _page(client, query, jurisdiction="ne"):
    r = client.get(f"/bills?jurisdiction={jurisdiction}&per_page=50{query}")
    assert r.status_code == 200, r.text
    return r.json()["results"]


def _mine_identifiers(client, query, added):
    """The identifiers of the bills this test added (by id: the shared fixtures may hold an equal identifier)."""
    ids = set(added.values())
    wanted = {v: k for k, v in added.items()}
    return [wanted[b["id"]] for b in _page(client, query) if b["id"] in ids]


def _walk(client, sort):
    """Every page of the Nebraska list, three to a page, in order (the API says how many pages there are)."""
    ids, page, max_page = [], 1, 1
    while page <= max_page:
        r = client.get(f"/bills?jurisdiction=ne&sort={sort}&per_page=3&page={page}")
        assert r.status_code == 200, r.text
        body = r.json()
        max_page = body["pagination"]["max_page"]
        ids += [b["id"] for b in body["results"]]
        page += 1
    return ids


# --- bill number ----------------------------------------------------------------------------------------------


def test_bill_number_ascending_is_the_natural_order(client, numbered):
    # relative order of the named shapes, whatever else the shared fixtures hold
    mine = _mine_identifiers(client, "&sort=bill_number_asc", numbered)
    assert mine == [
        "B 26-0029",
        "B 26-0130",
        "H 4001",
        "HB 2",
        "HB 2A",
        "HB 10",
        "HB 100",
        "HCR 5",
        "HJR 3",
        "S 10220",
        "SB 1",
        "SB 1-A",
        "SB 1A",
        "1022YH",
    ]


def test_bill_number_descending_reverses_everything_but_keeps_prefixless_last(
    client, numbered
):
    mine = _mine_identifiers(client, "&sort=bill_number_desc", numbered)
    assert mine == [
        "SB 1A",
        "SB 1-A",
        "SB 1",
        "S 10220",
        "HJR 3",
        "HCR 5",
        "HB 100",
        "HB 10",
        "HB 2A",
        "HB 2",
        "H 4001",
        "B 26-0130",
        "B 26-0029",
        "1022YH",
    ]


@pytest.mark.parametrize(
    "sort,descending", [("bill_number_asc", False), ("bill_number_desc", True)]
)
def test_the_whole_list_matches_an_independent_python_order(
    client, numbered, twins, sort, descending
):
    rows = _page(client, f"&sort={sort}")
    assert len(rows) < 50, "the fixture list must fit one page for this comparison"
    got = [b["id"] for b in rows]
    expected = [
        i for _, i in _expected([(b["identifier"], b["id"]) for b in rows], descending)
    ]
    assert got == expected


def test_paging_bill_number_order_is_stable_and_complete(client, numbered):
    full = [b["id"] for b in _page(client, "&sort=bill_number_asc")]
    paged = _walk(client, "bill_number_asc")
    assert paged == full
    assert len(set(paged)) == len(paged)


def test_a_very_long_digit_run_does_not_overflow_the_key_and_leading_zeros_do_not_matter(
    client,
):
    """The digit runs are compared as numbers (numeric, not int): a 20-digit run would overflow an int cast and
    turn the whole list into a 500. 'HB 02' is the number 2, so it sorts with 'HB 2' (the identifier breaks the tie)."""
    names = ["HB 99999999999999999999", "HB 3", "HB 02", "HB 2"]
    ids = {n: _add_bill(n) for n in names}
    try:
        for sort in ("bill_number_asc", "bill_number_desc"):
            r = client.get(f"/bills?jurisdiction=ne&per_page=50&sort={sort}")
            assert r.status_code == 200, r.text
        asc = [
            b["identifier"]
            for b in _page(client, "&sort=bill_number_asc")
            if b["id"] in set(ids.values())
        ]
        # 2 = 02 < 3 < the huge number; "HB 02" < "HB 2" as text ("0" before "2")
        assert asc == ["HB 02", "HB 2", "HB 3", "HB 99999999999999999999"]
    finally:
        for bill_id in ids.values():
            _delete_bill(bill_id)


# --- stage --------------------------------------------------------------------------------------------------------


# the six stage-3 bills of the `stages` fixture, newest latest action first (2020-06, 2020-03, 2020-01, 2019-12,
# 2019-05, 2019-01): the tie-break inside one stage, the same in both directions
STAGE3_NEWEST_FIRST = ["d3a", "d3b", "n3", "d3c", "old3", "d3d"]


@pytest.fixture
def stages():
    """One Nebraska bill per numbered stage (ZS 1 .. ZS 6), a Failed bill (stage set, stage_number NULL), an
    unfilled bill (everything NULL), and six bills in stage 3 that differ by their latest action date."""
    ids = {
        f"n{n}": _add_bill(
            f"ZS {n}",
            stage=f"stage {n}",
            stage_number=n,
            stage_group="committee",
            latest_action_date="2020-01-01",
        )
        for n in range(1, 7)
    }
    ids["failed"] = _add_bill(
        "ZS 7", stage="Failed", stage_group="failed", stopped_in="upper"
    )
    ids["null"] = _add_bill("ZS 8")
    # five more bills in stage 3 with different latest action dates (with only one other bill the id order could
    # happen to match the date order: with six, a missing date tie-break is caught almost surely)
    for name, date in (
        ("old3", "2019-05-05"),
        ("d3a", "2020-06-01"),
        ("d3b", "2020-03-01"),
        ("d3c", "2019-12-01"),
        ("d3d", "2019-01-01"),
    ):
        ids[name] = _add_bill(
            f"ZS {name}",
            stage="stage 3",
            stage_number=3,
            stage_group="passed_one",
            latest_action_date=date,
        )
    yield ids
    for bill_id in ids.values():
        _delete_bill(bill_id)


def _mine(client, sort, stages):
    wanted = {v: k for k, v in stages.items()}
    return [
        wanted[b["id"]] for b in _page(client, f"&sort={sort}") if b["id"] in wanted
    ]


def test_stage_ascending_numbered_first_then_failed_and_unfilled_last(client, stages):
    got = _mine(client, "stage_asc", stages)
    # stage 3: the newer action first (2020-01-01 before 2019-05-05)
    assert got[:11] == ["n1", "n2"] + STAGE3_NEWEST_FIRST + ["n4", "n5", "n6"]
    # Failed and unfilled are NULL stage_number: both after every numbered stage (their order is by id: either way)
    assert set(got[11:]) == {"failed", "null"}


def test_stage_descending_keeps_failed_and_unfilled_last_too(client, stages):
    got = _mine(client, "stage_desc", stages)
    assert got[:11] == ["n6", "n5", "n4"] + STAGE3_NEWEST_FIRST + ["n2", "n1"]
    # NULLs last in BOTH directions (Postgres would put them first for a plain DESC)
    assert set(got[11:]) == {"failed", "null"}


def test_stage_sort_paging_is_stable_and_complete(client, stages):
    for sort in ("stage_asc", "stage_desc"):
        full = [b["id"] for b in _page(client, f"&sort={sort}")]
        paged = _walk(client, sort)
        assert paged == full
        assert len(set(paged)) == len(paged)


def test_stage_sort_composes_with_the_stage_group_filter(client, stages):
    got = [
        b["id"]
        for b in _page(client, "&sort=stage_desc&stage_group=committee")
        if b["id"] in set(stages.values())
    ]
    assert got == [stages[f"n{n}"] for n in (6, 5, 4, 3, 2, 1)]


# --- the guard: no index serves these, so they need a jurisdiction or q ------------------------------------------


@pytest.mark.parametrize(
    "sort", ["stage_asc", "stage_desc", "bill_number_asc", "bill_number_desc"]
)
def test_without_a_jurisdiction_or_q_it_is_the_same_400(client, sort):
    r = client.get(f"/bills?sort={sort}")
    assert r.status_code == 400
    assert r.json()["detail"] == GUARD


@pytest.mark.parametrize(
    "sort", ["stage_asc", "stage_desc", "bill_number_asc", "bill_number_desc"]
)
def test_with_a_jurisdiction_or_a_q_it_is_allowed(client, sort):
    assert client.get(f"/bills?jurisdiction=ne&sort={sort}").status_code == 200
    assert client.get(f"/bills?q=bill&sort={sort}").status_code == 200


def test_the_existing_orders_are_unchanged(client):
    # the all-jurisdictions browse still works in the two latest-action orders only
    assert client.get("/bills?sort=latest_action_desc").status_code == 200
    assert client.get("/bills?sort=latest_action_asc").status_code == 200
    assert client.get("/bills?sort=updated_desc").status_code == 400
    assert client.get("/bills?jurisdiction=ne&sort=updated_desc").status_code == 200


def test_an_unknown_sort_is_still_a_422(client):
    assert client.get("/bills?jurisdiction=ne&sort=stage").status_code == 422
    assert client.get("/bills?jurisdiction=ne&sort=bill_number").status_code == 422
