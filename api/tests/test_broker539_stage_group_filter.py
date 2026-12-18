"""BROKER-539: the six-way `stage_group` filter on GET /bills and GET /ddp/search.

Ramon (2026-12-17): "still open is already in the /explore page, because we use the expiration date on the Voatz poll
for that. so i think all we need is the six-way filter that lets a user see the bill stages, whether it has a voatz
poll or not". The parameter is multi-valued (repeat it), takes only the six stored values, and a bill the stage fill
has not reached (NULL) never matches. Without the parameter nothing changes.
"""
import pytest
from sqlalchemy import text

from .conftest import engine
from .test_broker539_bill_stage import _add_bill, _delete_bill
from . import test_ddp_search
from .test_ddp_search import _ids

# test_ddp_search's Alaska/Wyoming world and its search client, reused as fixtures
world, built, api = test_ddp_search.world, test_ddp_search.built, test_ddp_search.api

GROUPS = ["introduced", "committee", "passed_one", "passed_both", "law", "failed"]


@pytest.fixture
def stages():
    """One Nebraska bill per group (SG 1 to SG 6, in the order of GROUPS) and one unfilled bill (SG 7)."""
    ids = {
        g: _add_bill(f"SG {n}", stage="x", stage_group=g)
        for n, g in enumerate(GROUPS, 1)
    }
    ids["null"] = _add_bill("SG 7")
    yield ids
    for bill_id in ids.values():
        _delete_bill(bill_id)


def _list(client, query):
    body = client.get(f"/bills?jurisdiction=ne&per_page=20{query}")
    assert body.status_code == 200, body.text
    return {b["id"] for b in body.json()["results"]}


@pytest.mark.parametrize("group", GROUPS)
def test_each_group_alone_returns_exactly_its_bills(client, stages, group):
    # the shared Nebraska fixtures are unfilled (NULL), so only this test's bill can match
    assert _list(client, f"&stage_group={group}") == {stages[group]}


def test_two_groups_together_are_an_or(client, stages):
    got = _list(client, "&stage_group=passed_one&stage_group=passed_both")
    assert got == {stages["passed_one"], stages["passed_both"]}


def test_all_six_return_every_filled_bill_and_never_the_unfilled_one(client, stages):
    got = _list(client, "".join(f"&stage_group={g}" for g in GROUPS))
    assert got == {stages[g] for g in GROUPS}


def test_an_unfilled_bill_is_present_without_the_filter_and_absent_with_it(
    client, stages
):
    assert stages["null"] in _list(client, "")
    assert stages["null"] not in _list(client, "&stage_group=introduced")


@pytest.mark.parametrize("value", ["done", "Introduced", "", "passed"])
def test_an_unknown_value_is_a_422_not_an_empty_list(client, value):
    r = client.get(f"/bills?jurisdiction=ne&stage_group={value}")
    assert r.status_code == 422


def test_a_known_value_beside_an_unknown_one_is_still_rejected(client):
    r = client.get("/bills?jurisdiction=ne&stage_group=law&stage_group=nope")
    assert r.status_code == 422


def test_it_composes_with_the_existing_filters_as_an_and(client, stages):
    assert _list(client, "&stage_group=law&identifier=SG 5") == {stages["law"]}
    # the bill is in the group but not the identifier asked for: AND, not OR
    assert _list(client, "&stage_group=law&identifier=SG 6") == set()
    # and a bill that has the identifier but is not in the group
    assert _list(client, "&stage_group=committee&identifier=SG 5") == set()
    # the jurisdiction scopes it too: none of these bills is in Ohio
    r = client.get("/bills?jurisdiction=oh&stage_group=law&per_page=20")
    assert r.status_code == 200 and not {b["id"] for b in r.json()["results"]} & set(
        stages.values()
    )


def test_the_total_and_pages_count_only_the_matching_bills(client, stages):
    url = "/bills?jurisdiction=ne&stage_group=introduced&stage_group=committee&stage_group=law"
    first = client.get(f"{url}&per_page=2&page=1").json()
    second = client.get(f"{url}&per_page=2&page=2").json()
    assert first["pagination"]["total_items"] == 3
    assert first["pagination"]["max_page"] == 2
    assert len(first["results"]) == 2 and len(second["results"]) == 1
    assert {b["id"] for b in first["results"] + second["results"]} == {
        stages[g] for g in ("introduced", "committee", "law")
    }


# --- /ddp/search -----------------------------------------------------------------------------------------------


def _set_group(bill_id, group):
    with engine.begin() as c:
        c.execute(
            text("UPDATE opencivicdata_bill SET stage_group = :g WHERE id = :id"),
            {"g": group, "id": bill_id},
        )


@pytest.fixture
def staged(built):
    """AK HB 1 (Medicaid) introduced, AK HB 12 (school lunch) law, AK SB 30 left NULL; WY HB 1 passed_both."""
    _set_group("ocd-bill/t309-ak-1", "introduced")
    _set_group("ocd-bill/t309-ak-12", "law")
    _set_group("ocd-bill/t309-wy-1", "passed_both")
    return built


def _bills(api, q, **params):
    r = api.get("/ddp/search", params={"q": q, "jurisdiction": ["AK"], **params})
    assert r.status_code == 200, r.text
    body = r.json()
    return {
        k: _ids([h for h in body[k] if h["entity_type"] == "bill"])
        for k in ("exact", "text", "names")
    }


def test_search_keeps_only_bills_in_the_chosen_groups_on_every_bill_leg(staged, api):
    # exact (bill number), full text and fuzzy title are the three bill legs
    assert _bills(api, "HB 12", stage_group=["law"])["exact"] == ["ocd-bill/t309-ak-12"]
    assert _bills(api, "HB 12", stage_group=["introduced"])["exact"] == []
    assert _bills(api, "school lunch programs", stage_group=["law"])["text"] == [
        "ocd-bill/t309-ak-12"
    ]
    assert _bills(api, "school lunch programs", stage_group=["failed"])["text"] == []
    assert _bills(api, "scool lunch", stage_group=["law"])["names"] == [
        "ocd-bill/t309-ak-12"
    ]
    assert _bills(api, "scool lunch", stage_group=["committee"])["names"] == []
    # the phrase variant of the full-text and fuzzy legs ("medicaid expansion" has two words)
    got = _bills(api, "medicaid expansion", stage_group=["introduced"])
    assert got["text"] == ["ocd-bill/t309-ak-1"]


def test_search_with_two_groups_matches_either(staged, api):
    got = _bills(api, "HB 12", stage_group=["introduced", "law"])
    assert got["exact"] == ["ocd-bill/t309-ak-12"]
    both = _bills(api, "medicaid expansion", stage_group=["introduced", "law"])
    assert both["text"] == ["ocd-bill/t309-ak-1"]


def test_search_unfilled_bill_never_matches_a_stage_filter_but_does_without_one(
    staged, api
):
    assert _bills(api, "SB 30")["exact"] == ["ocd-bill/t309-ak-30"]
    for group in GROUPS:
        assert _bills(api, "SB 30", stage_group=[group])["exact"] == []


def test_search_without_the_filter_is_unchanged(staged, api):
    assert _bills(api, "HB 12")["exact"] == ["ocd-bill/t309-ak-12"]
    assert _bills(api, "HB 1")["exact"] == ["ocd-bill/t309-ak-1"]


def test_search_filter_composes_with_the_jurisdiction(staged, api):
    wy = {"jurisdiction": ["WY"], "stage_group": ["passed_both"]}
    ok = api.get("/ddp/search", params={"q": "HB 1", **wy}).json()
    assert _ids(ok["exact"]) == ["ocd-bill/t309-wy-1"]
    # the same group in Alaska: nothing, the Wyoming bill is not Alaska's
    assert _bills(api, "HB 1", stage_group=["passed_both"])["exact"] == []


def test_search_unknown_value_is_a_422(staged, api):
    r = api.get(
        "/ddp/search", params={"q": "HB 1", "jurisdiction": ["AK"], "stage_group": "x"}
    )
    assert r.status_code == 422


def test_search_filter_leaves_people_alone(staged, api):
    r = api.get(
        "/ddp/search",
        params={"q": "Smithson", "jurisdiction": ["AK"], "stage_group": ["failed"]},
    ).json()
    assert [h["entity_type"] for h in r["names"]] == ["person"]
