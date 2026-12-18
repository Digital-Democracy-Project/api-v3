"""BROKER-539: the stored stage (stage, stage_number, stage_group, stopped_in) on the bill list and detail.

openstates-core computes and stores it on opencivicdata_bill; api-v3 only reads it. A bill the fill has not reached has
NULL in all four, and the bill routes (response_model_exclude_none) then leave the four keys out. The search rows
are covered in test_ddp_search.py (they read the same columns through a join).
"""
import datetime
import uuid

from sqlalchemy import select

from .conftest import TestingSessionLocal
from ..db.models import Bill, LegislativeSession

STAGE_KEYS = {"stage", "stage_number", "stage_group", "stopped_in"}


def _add_bill(identifier, **stage):
    """A bill in an existing Nebraska session with the given stage columns; returns its id (the caller deletes it)."""
    db = TestingSessionLocal()
    try:
        session = db.execute(select(LegislativeSession)).scalars().first()
        org = db.execute(
            select(Bill.from_organization_id).where(
                Bill.legislative_session_id == session.id
            )
        ).scalar()
        bill = Bill(
            id="ocd-bill/" + str(uuid.uuid4()),
            identifier=identifier,
            title="Stage test bill",
            legislative_session_id=session.id,
            from_organization_id=org,
            extras={},
            classification=["bill"],
            subject=[],
            created_at=datetime.datetime.utcnow(),
            updated_at=datetime.datetime.utcnow(),
            **stage,
        )
        db.add(bill)
        db.commit()
        return bill.id
    finally:
        db.close()


def _delete_bill(bill_id):
    db = TestingSessionLocal()
    try:
        db.delete(db.get(Bill, bill_id))
        db.commit()
    finally:
        db.close()


def test_bill_detail_carries_the_stored_stage(client):
    bill_id = _add_bill(
        "ST 1",
        stage="Failed",
        stage_number=None,
        stage_group="failed",
        stopped_in="upper",
    )
    try:
        body = client.get(f"/bills/{bill_id}").json()
        assert body["stage"] == "Failed"
        assert body["stage_group"] == "failed"
        assert body["stopped_in"] == "upper"
        # Failed and Vetoed carry no number (the broker's rule): NULL, so the key is left out
        assert "stage_number" not in body
    finally:
        _delete_bill(bill_id)


def test_bill_detail_stage_number_and_each_field_is_its_own(client):
    bill_id = _add_bill(
        "ST 2", stage="Passed one chamber", stage_number=3, stage_group="passed_one"
    )
    try:
        body = client.get(f"/bills/{bill_id}").json()
        assert (body["stage"], body["stage_number"], body["stage_group"]) == (
            "Passed one chamber",
            3,
            "passed_one",
        )
        # only a failed or vetoed bill stopped anywhere
        assert "stopped_in" not in body
    finally:
        _delete_bill(bill_id)


def test_bill_detail_with_null_stage_columns_is_a_clean_200(client):
    bill_id = _add_bill("ST 3")
    try:
        response = client.get(f"/bills/{bill_id}")
        assert response.status_code == 200
        assert STAGE_KEYS.isdisjoint(response.json())
    finally:
        _delete_bill(bill_id)


def test_bill_list_rows_carry_the_stage_and_unfilled_rows_do_not(client):
    filled = _add_bill(
        "ST 4", stage="Introduced", stage_number=1, stage_group="introduced"
    )
    empty = _add_bill("ST 5")
    try:
        rows = {
            b["id"]: b
            for b in client.get("/bills?jurisdiction=ne&per_page=20").json()["results"]
        }
        assert rows[filled]["stage_group"] == "introduced"
        assert rows[filled]["stage_number"] == 1
        assert STAGE_KEYS.isdisjoint(rows[empty])
    finally:
        _delete_bill(filled)
        _delete_bill(empty)
