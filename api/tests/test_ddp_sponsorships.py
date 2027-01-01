"""OPEN-1846: GET /ddp/sponsorships gives who sponsored a batch of bills. The rows are compared with what
`GET /bills?include=sponsorships` answers for the same bills (the read the broker used before)."""
from .conftest import query_logger

URL = "/ddp/sponsorships"


def listed_bills(client, jurisdiction):
    page, bills = 1, []
    while True:
        answer = client.get(
            f"/bills?jurisdiction={jurisdiction}&include=sponsorships&per_page=20&page={page}"
        ).json()
        bills += answer["results"]
        if page >= answer["pagination"]["max_page"]:
            return bills
        page += 1


def test_same_sponsorships_as_the_bill_list(client):
    expected, ids = set(), []
    for jurisdiction in ("oh", "ne"):
        for bill in listed_bills(client, jurisdiction):
            ids.append(bill["id"])
            expected |= {
                (bill["id"], jurisdiction, s["person"]["id"], s["classification"])
                for s in bill["sponsorships"]
                if s.get("person")
            }
    assert expected  # the fixtures have named sponsors
    response = client.get(URL, params=[("bill", i) for i in ids])
    assert query_logger.count == 1
    assert response.status_code == 200
    rows = response.json()["results"]
    assert {
        (r["bill_id"], r["jurisdiction"], r["person_id"], r["classification"])
        for r in rows
    } == expected


def test_only_the_asked_bills(client):
    sponsored = [b for b in listed_bills(client, "oh") if b["sponsorships"]][0]
    unknown = "00000000-0000-0000-0000-000000000000"  # a bare uuid is accepted
    rows = client.get(URL, params=[("bill", sponsored["id"]), ("bill", unknown)])
    assert {r["bill_id"] for r in rows.json()["results"]} == {sponsored["id"]}
    assert client.get(URL, params=[("bill", unknown)]).json() == {"results": []}


def test_refuses_too_many_none_or_a_bad_id(client):
    bill = "00000000-0000-0000-0000-000000000000"
    assert client.get(URL, params=[("bill", bill)] * 100).status_code == 200
    assert client.get(URL, params=[("bill", bill)] * 101).status_code == 400
    assert client.get(URL).status_code == 422
    assert client.get(URL, params=[("bill", "HB1")]).status_code == 400
