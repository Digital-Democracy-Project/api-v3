"""Bill counts for every jurisdiction and session in one request (OPEN-1483, for BROKER-759). Mounted at
/ddp/bill-counts; ddp-api's /openstates/* catch-all proxy forwards it with no ddp-api change.

The broker reads one `GET /bills?jurisdiction=..&session=..&per_page=1` per session to get `total_items`
(about 90 calls after a release). This counts the same rows, filtered the same way, grouped by jurisdiction and
session in one query. Read-only; `GET /bills` is unchanged.
"""
from typing import List

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlalchemy.orm import Session

from .auth import apikey_auth
from .bill_types import (
    EXCLUDE_INTRODUCED_DRAFTS_HELP,
    is_bill_type_clause,
    is_not_introduced_draft_clause,
)
from .db import get_db, models
from .ddp_search import _abbr

router = APIRouter(prefix="/ddp/bill-counts", tags=["ddp-bill-counts"])


class JurisdictionCount(BaseModel):
    jurisdiction: str = Field(..., example="ut", description="Abbreviation.")
    count: int


class SessionCount(JurisdictionCount):
    session: str = Field(..., example="2026")


class BillCounts(BaseModel):
    total: int
    jurisdictions: List[JurisdictionCount]
    sessions: List[SessionCount]


def _code(jurisdiction_id: str) -> str:
    try:
        return _abbr(jurisdiction_id).lower()
    except KeyError:  # a jurisdiction the metadata does not know: its id stands in
        return jurisdiction_id


@router.get("", response_model=BillCounts)
def bill_counts(
    bill_types_only: bool = Query(
        False,
        description="As on GET /bills: only real bill types, and not an introduced draft's own record.",
    ),
    exclude_introduced_drafts: bool = Query(
        False, description=EXCLUDE_INTRODUCED_DRAFTS_HELP
    ),
    auth: str = Depends(apikey_auth),
    db: Session = Depends(get_db),
):
    """How many bills each session of each jurisdiction holds, per jurisdiction, and in all: the number
    `GET /bills?jurisdiction=..&session=..&per_page=1` gives as `total_items` (a session with no bills counts 0)."""
    # the same joins and filters as GET /bills, so the numbers are the ones its pagination reports
    counted = (
        db.query(
            models.LegislativeSession.id,
            func.count(models.Bill.id),
        )
        .select_from(models.Bill)
        .join(models.Bill.legislative_session)
        .join(models.Bill.from_organization)
        .group_by(models.LegislativeSession.id)
    )
    if bill_types_only:
        counted = counted.filter(is_bill_type_clause(models.Bill.classification))
    if bill_types_only or exclude_introduced_drafts:
        counted = counted.filter(is_not_introduced_draft_clause(models))
    counts = dict(counted.all())

    sessions = [
        SessionCount(
            jurisdiction=_code(s.jurisdiction_id),
            session=s.identifier,
            count=counts.get(s.id, 0),
        )
        for s in db.query(
            models.LegislativeSession.id,
            models.LegislativeSession.jurisdiction_id,
            models.LegislativeSession.identifier,
        ).order_by(
            models.LegislativeSession.jurisdiction_id,
            models.LegislativeSession.identifier,
        )
    ]
    per_jurisdiction = {}
    for s in sessions:
        per_jurisdiction[s.jurisdiction] = (
            per_jurisdiction.get(s.jurisdiction, 0) + s.count
        )
    return BillCounts(
        total=sum(per_jurisdiction.values()),
        jurisdictions=[
            JurisdictionCount(jurisdiction=j, count=c)
            for j, c in sorted(per_jurisdiction.items())
        ],
        sessions=sessions,
    )
