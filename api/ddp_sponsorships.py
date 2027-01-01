"""
Who sponsored each of a batch of bills, in one read (OPEN-1846, for BROKER-1072). Mounted at /ddp/sponsorships.
ddp-api's /openstates/* catch-all proxy forwards it with no ddp-api change.

The broker's weekly legislator topic index read `GET /bills?sponsor=<person>&include=sponsorships` for every legislator,
20 bills a page: tens of thousands of requests, each bill sent again for each of its sponsors. It needs only, for the
bills that carry a topic, who sponsored each and how. Read-only; `GET /bills` is unchanged. The cap on bills is the
page: the caller sends its bills in batches.
"""
from typing import List, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from .auth import apikey_auth
from .jurisdiction_codes import jurisdiction_code
from .db import get_db, models

MAX_BILLS = 100  # 100 ids keep the request line near 5 KB

router = APIRouter(prefix="/ddp/sponsorships", tags=["ddp-sponsorships"])


class Sponsorship(BaseModel):
    bill_id: str = Field(..., example="ocd-bill/12345678-0000-1111-2222-333344445555")
    jurisdiction: str = Field(..., example="ut", description="Abbreviation.")
    person_id: str = Field(
        ..., example="ocd-person/12345678-0000-1111-2222-333344445555"
    )
    classification: Optional[str] = Field(None, example="primary")


class Sponsorships(BaseModel):
    results: List[Sponsorship]


def _bill_id(value: str) -> str:
    """The stored id of one asked bill. Anything else is refused: an id we cannot read must not answer "no sponsors"."""
    if value.startswith("ocd-bill/"):
        return value
    try:
        return f"ocd-bill/{UUID(value)}"
    except ValueError:
        raise HTTPException(400, "each bill must be a bill id (ocd-bill/<uuid>)")


@router.get("", response_model=Sponsorships)
def sponsorships(
    bill: List[str] = Query(
        ...,
        description=f"Bill ids (ocd-bill/<uuid> or the bare uuid), 1 to {MAX_BILLS}.",
    ),
    auth: str = Depends(apikey_auth),
    db: Session = Depends(get_db),
):
    """Every sponsorship that names a person on the given bills: the rows `GET /bills?include=sponsorships` gives for
    those bills. A bill we do not hold, and a sponsor that is a committee or an unmatched name, give no row."""
    if len(bill) > MAX_BILLS:
        raise HTTPException(
            400, f"can only provide up to {MAX_BILLS} bills in one request"
        )
    ids = [_bill_id(b) for b in bill]
    # the same joins as GET /bills, so a bill it does not list gives nothing here either
    rows = (
        db.query(
            models.BillSponsorship.bill_id,
            models.LegislativeSession.jurisdiction_id,
            models.BillSponsorship.person_id,
            models.BillSponsorship.classification,
        )
        .select_from(models.Bill)
        .join(models.Bill.legislative_session)
        .join(models.Bill.from_organization)
        .join(models.Bill.sponsorships)
        .filter(models.Bill.id.in_(ids), models.BillSponsorship.person_id.isnot(None))
    )
    return Sponsorships(
        results=[
            Sponsorship(
                bill_id=bill_id,
                jurisdiction=jurisdiction_code(jurisdiction_id),
                person_id=person_id,
                classification=classification,
            )
            for bill_id, jurisdiction_id, person_id, classification in rows
        ]
    )
