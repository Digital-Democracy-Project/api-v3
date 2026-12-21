"""LegBot's bulk read of every bill's newest version (OPEN-1788, for SYNC-281 / BROKER-921). Mounted at
/ddp/legbot/*; ddp-api's /openstates/* catch-all proxy forwards it with no ddp-api change.

For one jurisdiction and session, GET /latest-versions lists per bill which version api-v3 calls the latest, how many
versions are classified, and whether a changelog is possible, with no raw text, so ddp-sync can compare every bill's
newest upstream version with the broker's artifacts in a few calls instead of one detail request per bill.

It cannot disagree with the bill detail: the latest version is chosen by `BillPagination._version_lineage`, the very
code the detail endpoint runs (core's version_sort_key; a paper the archiver flagged not-a-bill-version, or a textless
one above an older version with text, never wins: OPEN-422), and the archived document by `_archived_row_for`.
Read-only. Pages like /ddp/embedding/ledger.
"""
from typing import List, Optional

import datetime

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlalchemy.orm import Session, selectinload

from . import bills as bills_module
from .auth import apikey_auth
from .bill_types import (
    EXCLUDE_INTRODUCED_DRAFTS_HELP,
    is_bill_type_clause,
    is_not_introduced_draft_clause,
)
from .db import get_db, models
from .ddp_search import _jurisdiction_ids

router = APIRouter(prefix="/ddp/legbot", tags=["ddp-legbot"])

DEFAULT_LIMIT = 200
MAX_LIMIT = (
    500  # bills per page; each bill costs one picker query per classified version
)


class LatestVersion(BaseModel):
    note: str = Field(..., example="Introduced")
    date: Optional[str] = Field(
        None, description="The version's date as stored; null when blank."
    )
    version_stage: str = Field(..., example="introduced")
    version_ordinal: int = Field(
        ..., description="Position in the bill's classified versions, oldest 0."
    )
    archived_document_id: Optional[int] = Field(
        None,
        description="ddp_bill_version_document id of the chosen document; null when the version has no usable text.",
    )
    archived_updated_at: Optional[datetime.datetime] = None
    text_chars: int = Field(
        0,
        description="Length of that document's text (0 when there is none), so the caller applies its own empty rule.",
    )


class LatestVersionBill(BaseModel):
    ocd_bill_id: str = Field(
        ..., description="Bare uuid, without the ocd-bill/ prefix."
    )
    identifier: str = Field(..., example="HB 1")
    title: str
    latest_version: Optional[LatestVersion] = Field(
        None, description="Null when the bill has no classified version."
    )
    classified_versions: int = Field(
        ..., description="Versions the bill detail places in its lineage."
    )
    changelog_possible: bool = Field(
        ...,
        description=(
            "Some classified version after the oldest has a computed diff_from_previous_version, "
            "as the bill detail reports it."
        ),
    )
    unplaced_only: bool = Field(
        ...,
        description=(
            "The bill has versions but none can be placed (unknown stage, or flagged not-a-bill-version): "
            "it has no latest version, and is listed anyway."
        ),
    )


class LatestVersionsPage(BaseModel):
    results: List[LatestVersionBill]
    session_bill_count: int = Field(
        ...,
        description=(
            "Bills of the session under the same bill_types_only / exclude_introduced_drafts filters, whatever "
            "`after` and `unplaced_only` say: the sum of every page's results equals it when `unplaced_only` is off."
        ),
    )
    next_after: Optional[str] = Field(
        None,
        description=(
            "Pass as `after` for the next page; null exactly when there are no more bills. A position in the "
            "session's bills (an opaque bill id), not a count: with `unplaced_only` a page can return fewer bills "
            "than `limit`, even none, and still have more."
        ),
    )


def _bill_filters(query, bill_types_only, exclude_introduced_drafts):
    if bill_types_only:
        query = query.filter(is_bill_type_clause(models.Bill.classification))
    if bill_types_only or exclude_introduced_drafts:
        query = query.filter(is_not_introduced_draft_clause(models))
    return query


@router.get("/latest-versions", response_model=LatestVersionsPage)
def latest_versions(
    jurisdiction: str = Query(
        ..., description="Jurisdiction abbreviation, e.g. nj or us."
    ),
    session: str = Query(..., description="Session identifier, e.g. 2026."),
    after: Optional[str] = Query(
        None,
        description="Keyset cursor: the previous page's next_after (an ocd-bill id).",
    ),
    limit: int = Query(
        DEFAULT_LIMIT, ge=1, le=MAX_LIMIT, description="Bills per page."
    ),
    bill_types_only: bool = Query(
        False, description="As on GET /bills: only real bill types."
    ),
    exclude_introduced_drafts: bool = Query(
        False, description=EXCLUDE_INTRODUCED_DRAFTS_HELP
    ),
    unplaced_only: bool = Query(
        False,
        description="Only bills whose versions are all unplaced (`unplaced_only` true on the row).",
    ),
    auth: str = Depends(apikey_auth),
    db: Session = Depends(get_db),
):
    """Each bill of one session with its latest version by the bill detail's own rule, keyset-paged by bill id,
    no raw text."""
    jids = _jurisdiction_ids([jurisdiction])
    in_session = (
        models.LegislativeSession.jurisdiction_id.in_(jids),
        models.LegislativeSession.identifier == session,
    )
    scope = _bill_filters(
        db.query(models.Bill).join(
            models.LegislativeSession,
            models.Bill.legislative_session_id == models.LegislativeSession.id,
        ),
        bill_types_only,
        exclude_introduced_drafts,
    ).filter(*in_session)
    total = scope.with_entities(func.count(models.Bill.id)).scalar()
    query = scope.options(
        selectinload(models.Bill.versions).selectinload(models.BillVersion.links),
        selectinload(models.Bill.legislative_session).selectinload(
            models.LegislativeSession.jurisdiction
        ),
    ).order_by(models.Bill.id)
    if after:
        query = query.filter(models.Bill.id > after)
    bills = query.limit(
        limit + 1
    ).all()  # one extra tells us whether this is the last page
    more = len(bills) > limit
    bills = bills[:limit]

    results = []
    pick = bills_module.BillPagination._archived_row_for
    for bill in bills:
        ordered, _, stage_of, _ = bills_module.BillPagination._version_lineage(db, bill)
        placed_none = bool(bill.versions) and not ordered
        if unplaced_only and not placed_none:
            continue
        # the document each classified version reads from, as the detail attaches it; the oldest has no
        # transition into it, so its diff does not count
        rows = [pick(db, bill, v) for v in ordered]
        latest = None
        if ordered:
            row = rows[-1]
            latest = LatestVersion(
                note=ordered[-1].note,
                date=ordered[-1].date or None,
                version_stage=bills_module.STAGE_LABELS[stage_of(ordered[-1])],
                version_ordinal=len(ordered) - 1,
                archived_document_id=row.id if row is not None else None,
                archived_updated_at=row.updated_at if row is not None else None,
                text_chars=len(row.raw_text) if row is not None else 0,
            )
        results.append(
            LatestVersionBill(
                ocd_bill_id=bill.id.removeprefix("ocd-bill/"),
                identifier=bill.identifier,
                title=bill.title,
                latest_version=latest,
                classified_versions=len(ordered),
                changelog_possible=any(
                    r is not None and r.diff_from_previous_version for r in rows[1:]
                ),
                unplaced_only=placed_none,
            )
        )
    return LatestVersionsPage(
        results=results,
        session_bill_count=total,
        next_after=bills[-1].id if more else None,
    )
