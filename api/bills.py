import re
import datetime
from typing import Optional, List
from enum import Enum
from fastapi import APIRouter, Depends, Query, HTTPException
from sqlalchemy import Numeric, cast, func, desc, nullslast
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import contains_eager, object_session, selectinload
from openstates.utils.transformers import fix_bill_id
from openstates.utils.version_ordering import (
    STAGE_AMENDMENT,
    STAGE_CHAMBER_PASSAGE,
    STAGE_CURRENT_TEXT,
    STAGE_ENACTED,
    STAGE_FINAL_PASSAGE,
    STAGE_INTRODUCED,
    STAGE_UNKNOWN,
    origin_chamber,
    version_sort_key,
    version_stage,
)
from .db import SessionLocal, get_db, models
from .schemas import Bill, StageGroup
from .pagination import Pagination
from .auth import apikey_auth
from .utils import jurisdiction_filter
from .version_text import reads_text
from .bill_version_flag import (
    baseline_column_present,
    flag_column_present,
    relation_label_column_present,
)
from .bill_types import (
    EXCLUDE_INTRODUCED_DRAFTS_HELP,
    is_bill_type_clause,
    is_not_introduced_draft_clause,
)
from .document_choice import preferred_document

# DDP: stable, human-readable names for version_ordering's numeric stages, exposed as
# `version_stage` so consumers (ddp-sync's knowledge-base embedding hook) carry the
# classifier's own answer instead of re-implementing note_stage(). Read through version_stage(),
# the state-aware reading (OPEN-1414): a state's own rule in core (Tennessee's "Current Version",
# OPEN-1407) gives a stage where note_stage() alone gives none; for every other note it is note_stage().
# A new core stage needs its label here: STAGE_LABELS[...] is indexed with whatever version_stage() returns.
STAGE_LABELS = {
    STAGE_INTRODUCED: "introduced",
    STAGE_AMENDMENT: "amendment",
    STAGE_CHAMBER_PASSAGE: "chamber_passage",
    STAGE_FINAL_PASSAGE: "final_passage",
    STAGE_ENACTED: "enacted",
    # OPEN-1414: a state that publishes only the bill's current text (core's STAGE_CURRENT_TEXT, Tennessee).
    # It has a stage (placed, sorted last by version_sort_key) but is no fixed step of the bill's life.
    STAGE_CURRENT_TEXT: "current_text",
    STAGE_UNKNOWN: "unknown",
}


class BillInclude(str, Enum):
    sponsorships = "sponsorships"
    abstracts = "abstracts"
    other_titles = "other_titles"
    other_identifiers = "other_identifiers"
    actions = "actions"
    sources = "sources"
    documents = "documents"
    versions = "versions"
    votes = "votes"
    related_bills = "related_bills"


class BillSortOption(str, Enum):
    updated_asc = "updated_asc"
    updated_desc = "updated_desc"
    first_action_asc = "first_action_asc"
    first_action_desc = "first_action_desc"
    latest_action_asc = "latest_action_asc"
    latest_action_desc = "latest_action_desc"
    # BROKER-539 / NEXT-257: the bill list by the stored stage ("Furthest along" = stage_desc, "Earliest stage" =
    # stage_asc) and by bill number (natural order: HB 2 before HB 10). NOT served by an index, so, like the other
    # non-latest-action orders, they need a jurisdiction or q to narrow the query (ALL_JURISDICTIONS_SORTS below).
    stage_asc = "stage_asc"
    stage_desc = "stage_desc"
    bill_number_asc = "bill_number_asc"
    bill_number_desc = "bill_number_desc"


# The orders a list of every jurisdiction may be read in (OPEN-469 newest first, OPEN-629 oldest first): both are
# served by an index, so a browse with no jurisdiction and no q never sorts the whole table by another column.
ALL_JURISDICTIONS_SORTS = (
    BillSortOption.latest_action_desc,
    BillSortOption.latest_action_asc,
)


# NEXT-257: the bill number as a sort key, computed in the query (no stored column, no migration, no state code).
# An identifier is split into (1) its letter prefix, (2) every run of digits as a whole number, in order, then the
# caller breaks ties by the full identifier and Bill.id. So HB 2 < HB 2A < HB 10 < HB 100, B 26-0029 < B 26-0130 (the
# term, then the serial), and an identifier with no letter prefix (Iowa's 1022YH) has a NULL prefix and sorts last in
# both directions. COLLATE "C" on the text parts: the database's default collation (en_US.utf8) orders case and
# punctuation like a dictionary, but the broker merges several of these lists itself and compares with plain string
# comparison, so the two orders must agree.
def _bill_number_keys():
    prefix = func.substring(models.Bill.identifier, "^[A-Za-z]+").collate("C")
    runs = cast(
        func.string_to_array(
            func.btrim(
                func.regexp_replace(models.Bill.identifier, "[^0-9]+", " ", "g"), " "
            ),
            " ",
        ),
        ARRAY(Numeric),
    )
    return prefix, runs, models.Bill.identifier.collate("C")


class BillPagination(Pagination):
    ObjCls = Bill
    IncludeEnum = BillInclude
    include_map_overrides = {
        BillInclude.sponsorships: ["sponsorships", "sponsorships.person"],
        BillInclude.versions: ["versions", "versions.links"],
        BillInclude.documents: ["documents", "documents.links"],
        BillInclude.votes: [
            "votes",
            "votes.votes",
            "votes.counts",
            "votes.sources",
            "votes.votes.voter",
        ],
        BillInclude.actions: ["actions", "actions.related_entities"],
    }
    max_per_page = 20
    # OPEN-493: the bare list (no include=) allows 50 a page, so the website's 50-row page is one call and one count
    # instead of three; an include= keeps 20 (the heavier answers stay bounded). The default per_page is unchanged.
    max_per_page_without_includes = 50

    @classmethod
    def select_or_noload(cls, query, includes):
        """OPEN-641: with include=related_bills, also load each link's ddp_relation_label in the same select-in query,
        but only where the database has the column (relation_label_column_present); otherwise `label` is null."""
        query = super().select_or_noload(query, includes)
        if (
            includes
            and BillInclude.related_bills in includes
            and relation_label_column_present(query.session)
        ):
            query = query.options(
                selectinload(models.Bill.related_bills).undefer(
                    models.RelatedBill.ddp_relation_label
                )
            )
        return query

    @classmethod
    def _archived_row_for(cls, db, data, version):
        """The BillVersionDocument row archive_bill_versions() stored for `version`, or None.
        BillVersionDocument isn't FK-linked to BillVersion (see its docstring in
        db/models/bills.py), so this matches by content instead: bill + version note/date +
        link url, same natural key openstates-core's archive_bill_versions() writes. When a
        version has several archived formats, document_choice.preferred_document() picks one:
        XML, then OpenDocument (OPEN-516: Pennsylvania's printing with struck-out words left
        out; its older PDFs stay stored), then PDF, then anything else, last source_url within
        a type (OPEN-317, OPEN-369). Search indexes the same choice (OPEN-533). Whitespace-only
        text does not count as text (OPEN-365). Every request, and every instance replicating
        the table, picks the same row."""
        if not version.links:
            return None

        urls = [link.url for link in version.links]
        archived = (
            db.query(models.BillVersionDocument)
            .filter(
                models.BillVersionDocument.bill_id == data.id,
                models.BillVersionDocument.version_note == version.note,
                models.BillVersionDocument.version_date == version.date,
                models.BillVersionDocument.source_url.in_(urls),
                models.BillVersionDocument.is_error.is_(False),
            )
            .all()
        )
        # URLs are compared in Python (inside preferred_document), not by the database: the
        # archiver orders links by Python's string comparison, and a database collation can order
        # URLs differently. The IN filter above excludes a NULL source_url and the table is unique
        # per (bill, note, date, url), so every row here has a comparable URL and no two rows tie.
        # OPEN-365: whitespace-only text (an image-only PDF) is not text. A blank PDF used to win
        # here over the same version's HTML, so LegBot was handed the blank.
        return preferred_document(
            [row for row in archived if row.raw_text and row.raw_text.strip()],
            media_type=lambda row: row.media_type,
            source_url=lambda row: row.source_url,
        )

    @classmethod
    def _attach_archived_document(cls, db, data, obj, version):
        """Attach archived raw_text (OPEN-13) -- and, since PLAN-bill-document-provenance.md
        Phase 8's bill_changelog work, diff_from_previous_version -- to `version`'s preferred
        link/version object. DDP: also `archived_document_id`, the chosen row's primary key
        (ddp_bill_version_document.id), so a consumer can key a per-version document on it.

        Returns the chosen BillVersionDocument row (so callers needing its raw_text for
        something other than the response body, e.g. bill_changelog's old_bill_source, don't
        have to re-query), or None if nothing archived matches.
        """
        chosen = cls._archived_row_for(db, data, version)
        if chosen is None:
            return None

        version_obj = obj.versions[list(data.versions).index(version)]
        version_obj.diff_from_previous_version = chosen.diff_from_previous_version
        version_obj.archived_document_id = chosen.id
        version_obj.archived_updated_at = chosen.updated_at
        for link_index, link_row in enumerate(version.links):
            if link_row.url == chosen.source_url:
                version_obj.links[link_index].raw_text = chosen.raw_text
                break
        return chosen

    @classmethod
    def _stored_version_values(cls, db, data):
        """OPEN-540: the values the archiver stores per document, for this bill, in one query:
        ({archived document id: (is_bill_version, diff_baseline_id)}, flagged, not_versions).
        `flagged` (OPEN-422): {(note, date)} of versions with a document the archiver flagged
        is_bill_version = False (a procedural paper, not a bill version); NULL (not decided) and a
        database without the column flag nothing. The archiver derives the flag from the note, so
        every saved format of a version carries the same answer. `not_versions` is the same
        (note, date) set counting a document whose text extraction failed too (a blank committee amendment is
        flagged False and errored; any False wins, as in `flagged`); the rule that keeps a textless paper out of
        latest/previous needs it. All come from the same rows so a
        detail request still costs one query here (test_bills counts them). A column the database does not
        have yet reads as None (api/bill_version_flag.py); neither present means no query."""
        flag = flag_column_present(db)
        baseline = baseline_column_present(db)
        if not flag and not baseline:
            return {}, set(), set()
        doc = models.BillVersionDocument
        columns = [doc.id, doc.version_note, doc.version_date, doc.is_error]
        if flag:
            columns.append(doc.is_bill_version)
        if baseline:
            columns.append(doc.diff_baseline_id)
        values, flagged, not_versions = {}, set(), set()
        for row in db.query(*columns).filter(doc.bill_id == data.id):
            doc_id, note, date, is_error, *rest = row
            is_bill_version = rest.pop(0) if flag else None
            values[doc_id] = (is_bill_version, rest.pop(0) if baseline else None)
            if is_bill_version is False:
                not_versions.add((note, date))
                if is_error is False:
                    flagged.add((note, date))
        return values, flagged, not_versions

    @staticmethod
    def _set_clean_fields(version_obj, version, row, placed, stored):
        """OPEN-540 (PLAN-state-specific-handling §4.4, C5): the clean-data fields, added beside the
        existing ones. `row` is the archived document the version is read from (_archived_row_for),
        `placed` whether the version takes part in latest/previous (known stage, not flagged)."""
        version_obj.current_document_id = row.id if row is not None else None
        is_bill_version, baseline = (
            stored.get(row.id, (None, None)) if row is not None else (None, None)
        )
        version_obj.is_bill_version = is_bill_version
        version_obj.diff_baseline_id = baseline
        # A real bill version with extracted text (§4.4). Real: placed in the sequence, or a version
        # whose name core cannot place but the archiver stored as a bill version (Ramon, 2026-11-16:
        # "Count them as full text"). An undecided (NULL) unplaced version is not counted.
        version_obj.is_full_text = row is not None and (
            placed or is_bill_version is True
        )
        version_obj.version_date = version.date or None

    @classmethod
    def _version_lineage(cls, db, data):
        """The rule that places a bill's versions (OPEN-92, OPEN-422, OPEN-1414, OPEN-1498), shared by the bill detail
        and /ddp/legbot/latest-versions so the two cannot disagree: (ordered, unplaced, stage_of, stored). `ordered`
        is the placed versions oldest first (its last item is `latest`); `unplaced(version)` is True for a version
        outside it; `stored` is _stored_version_values' first item."""
        stored, flagged, not_versions = cls._stored_version_values(db, data)

        jurisdiction_name = data.legislative_session.jurisdiction.name

        # OPEN-1498: a state that reads a version's stage from its page text (South Carolina's dated printings) is
        # given each version's archived text; every other state is read from the note alone, as before, and no row is
        # looked up for it.
        texts = {}
        if reads_text(jurisdiction_name):
            for version in data.versions:
                row = cls._archived_row_for(db, data, version)
                texts[id(version)] = row.raw_text if row is not None else None

        def stage_of(version):
            # OPEN-1414: the state-aware reading, the one version_sort_key below uses.
            return version_stage(
                jurisdiction_name, version.note, texts.get(id(version))
            )[0]

        textless_papers = set()

        def unplaced(version):
            # A note the stage classifier cannot place, or a document the archiver flagged as
            # not a bill version (OPEN-422): both stay out of latest/previous and the lineage.
            # So does a paper with no text above an older version that has some (see below).
            return (
                stage_of(version) == STAGE_UNKNOWN
                or (version.note, version.date) in flagged
                or id(version) in textless_papers
            )

        # OPEN-92: "latest"/"previous" must be resolved via openstates-core's own audited,
        # content-based stage classifier (version_sort_key, OPEN-34) -- not a naive (date,
        # note) alphabetical sort. A naive sort gets this wrong for most jurisdictions:
        # BillVersion.date is blank 100% of the time outside US federal, so it degrades to a
        # pure alphabetical note-string sort, which has no relationship to real chronology
        # (e.g. "Enrolled" < "Introduced" alphabetically, but Enrolled is the later stage).
        # OPEN-538: these rules are imported from DDP's openstates-core fork
        # (openstates.utils.version_ordering), the same module the archiver and
        # recompute-diff-order use; api-v3 keeps no copy (see the Dockerfile).
        #
        # A version whose note doesn't match any known stage (STAGE_UNKNOWN) is excluded from
        # latest/previous selection entirely, matching openstates-core's own
        # archive_bill_versions()/text_extract.py posture: a version this classifier can't
        # confidently place is never guessed into the diff lineage.
        ordered = sorted(
            (v for v in data.versions if not unplaced(v)),
            key=lambda v: version_sort_key(
                v.note,
                v.date,
                [link.url for link in v.links],
                origin_chamber(data.identifier),
                jurisdiction_name,
                texts.get(id(v)),
            ),
        )
        # A paper that is not a bill version and has no usable text does not take `latest` while an older
        # placed version has text: its blank committee amendment used to hide the Introduced text from
        # LegBot, which reads versions[-1]. It is still returned, labelled unknown like the other unplaced
        # ones. Only the newest place is looked at (Ramon, 2026-12-19: `previous` stays as it was); an
        # amendment with real text is not a textless paper, and a version the archiver flagged True or left
        # undecided is never demoted.
        while (
            len(ordered) > 1
            and (ordered[-1].note, ordered[-1].date) in not_versions
            and cls._archived_row_for(db, data, ordered[-1]) is None
            and any(cls._archived_row_for(db, data, v) for v in ordered[:-1])
        ):
            textless_papers.add(id(ordered.pop()))
        return ordered, unplaced, stage_of, stored

    @classmethod
    def postprocess_includes(cls, obj, data, includes, *, detail=False):
        """
        Attach archived raw_text (OPEN-13) and diff_from_previous_version to every
        classifiable version's preferred link (OPEN-118; originally just the latest version
        and the one immediately before it, per PLAN-bill-document-provenance.md Phase 8's
        bill_changelog work, ddp-infra "excellent news" fix 2026-07-30) -- single-bill detail
        queries only, a paginated /bills list never gets full document text, to keep response
        size bounded.
        """
        if not detail or BillInclude.versions not in includes or not data.versions:
            return

        db = object_session(data)
        ordered, unplaced, stage_of, stored = cls._version_lineage(db, data)
        # DDP: STAGE_UNKNOWN versions stay out of latest/previous and the diff lineage, and
        # keep NO link-level raw_text or diff (LegBot's readers take versions[-1]/[-2] and
        # must not start seeing them). They are still archived documents, though; expose
        # their id and text in separate, additive fields so an embedding consumer can index
        # them labelled "unknown".
        for version in data.versions:
            if not unplaced(version):
                continue
            version_obj = obj.versions[list(data.versions).index(version)]
            version_obj.version_stage = STAGE_LABELS[STAGE_UNKNOWN]
            row = cls._archived_row_for(db, data, version)
            cls._set_clean_fields(version_obj, version, row, False, stored)
            if row is not None:
                version_obj.archived_document_id = row.id
                version_obj.archived_updated_at = row.updated_at
                version_obj.archived_raw_text = row.raw_text

        if not ordered:
            return

        # OPEN-118: every classifiable version gets its own archived raw_text and
        # diff_from_previous_version resolved here, not just the latest version and the one
        # immediately before it -- NEXT-23 (via BROKER-101's /api/bill-versions/history/
        # endpoint) lets a reader pick any version transition, so a diff must be resolvable
        # for every hop, not only the last one. Both fields are already computed and archived
        # per-version by archive_bill_versions(), never re-derived here; a version whose stage
        # note is unclassifiable (excluded from `classifiable` above) still never gets either
        # field, same as before this change. Response size stays single-bill-detail-bound --
        # this widens the bound from "2 versions" to "this bill's own version count", it
        # doesn't remove the bound (the paginated /bills list is untouched, see below).
        for ordinal, version in enumerate(ordered):
            row = cls._attach_archived_document(db, data, obj, version)
            # DDP: the classifier's own stage and this version's position in the order it
            # just produced, so consumers never re-derive either (classifiable versions only).
            version_obj = obj.versions[list(data.versions).index(version)]
            cls._set_clean_fields(version_obj, version, row, True, stored)
            version_obj.version_stage = STAGE_LABELS[stage_of(version)]
            version_obj.version_ordinal = ordinal

        # SYNC-16: ddp-sync's local_openstates_client.py used to re-derive "latest"/
        # "previous" itself via the same naive (date, note) sort this fix just removed --
        # the whole point of OPEN-90 is that no downstream consumer should ever need to
        # re-derive this ordering again. Reorder obj.versions in place (unknown-stage
        # versions first, in their original relative order, then the classifiable ones in
        # correct chronological order) so the JSON response's own `versions` array always
        # ends with [..., previous, latest] by plain array position -- a caller can take
        # versions[-1]/versions[-2] directly, no re-sort of its own required. This changes
        # array order only, never which/how many versions are returned.
        data_versions = list(data.versions)
        unknown_stage_indexes = [i for i, v in enumerate(data_versions) if unplaced(v)]
        ordered_indexes = [data_versions.index(v) for v in ordered]
        obj.versions = [obj.versions[i] for i in unknown_stage_indexes] + [
            obj.versions[i] for i in ordered_indexes
        ]


router = APIRouter()


_likely_bill_id = re.compile(r"\w{1,3}\s*\d{1,5}")


def base_query(db):
    return (
        db.query(models.Bill)
        .join(models.Bill.legislative_session)
        .join(models.LegislativeSession.jurisdiction)
        .join(models.Bill.from_organization)
        .options(
            contains_eager(
                models.Bill.legislative_session, models.LegislativeSession.jurisdiction
            )
        )
        .options(contains_eager(models.Bill.from_organization))
    )


@router.get(
    "/bills",
    response_model=BillPagination.response_model(),
    response_model_exclude_none=True,
    tags=["bills"],
)
async def bills_search(
    jurisdiction: Optional[str] = Query(
        None, description="Filter by jurisdiction name or ID."
    ),
    session: Optional[str] = Query(None, description="Filter by session identifier."),
    chamber: Optional[str] = Query(
        None, description="Filter by chamber of origination."
    ),
    identifier: Optional[List[str]] = Query(
        [],
        description="Filter to only include bills with this identifier.",
    ),
    classification: Optional[str] = Query(
        None, description="Filter by classification, e.g. bill or resolution"
    ),
    bill_types_only: bool = Query(
        False,
        description=(
            "OPEN-519: only items whose classification is a bill type (api/bill_types.py), so papers "
            "filed under bill numbers that are not bills (reports, orders, communications, study "
            "requests) are neither listed nor counted. OPEN-861: nor is a bill draft's own record once "
            "the draft is introduced as a bill. Off by default."
        ),
    ),
    exclude_introduced_drafts: bool = Query(
        False, description=EXCLUDE_INTRODUCED_DRAFTS_HELP
    ),
    subject: Optional[List[str]] = Query(
        [], description="Filter by one or more subjects."
    ),
    updated_since: Optional[str] = Query(
        None,
        description="Filter to only include bills with updates since a given date.",
    ),
    created_since: Optional[str] = Query(
        None, description="Filter to only include bills created since a given date."
    ),
    document_updated_since: Optional[str] = Query(
        None,
        description=(
            "Filter to only include bills with an archived version document "
            "(ddp_bill_version_document) updated since a given date. SYNC-65: distinct from "
            "updated_since -- archive_bill_versions() never touches Bill.updated_at, only "
            "the document row's own updated_at, so a bill whose text was just archived does "
            "not necessarily show up under updated_since."
        ),
    ),
    vote_updated_since: Optional[str] = Query(
        None,
        description=(
            "Filter to only include bills with a vote event updated since a given date. "
            "OPEN-377: distinct from updated_since -- the importer saves vote events on their "
            "own and does not bump Bill.updated_at for them, so a vote imported after its "
            "bill last changed does not show up under updated_since. Send an explicit UTC "
            "offset (2026-03-01T00:00:00+00:00, with the + sent as %2B in a URL); a value "
            "without one is read as UTC, and a trailing Z is rejected (Python 3.9), as for "
            "the other *_since filters."
        ),
    ),
    action_since: Optional[str] = Query(
        None,
        description="Filter to only include bills with an action since a given date.",
    ),
    sort: Optional[BillSortOption] = Query(
        BillSortOption.updated_desc,
        description=(
            "Desired sort order for bill results. NEXT-257: stage_desc (furthest along first) and stage_asc "
            "(earliest stage first) order by the stored stage_number, with a bill the stage fill has not reached "
            "and Failed / Vetoed (no number) last in both directions; bill_number_asc / bill_number_desc order by "
            "the letter prefix, then each run of digits as a whole number (HB 2 before HB 10), with an identifier "
            "that has no letter prefix last. These four, like every order but the two latest-action ones, need a "
            "jurisdiction or q."
        ),
    ),
    sponsor: Optional[str] = Query(
        None,
        description="Filter to only include bills sponsored by a given name or person ID.",
    ),
    sponsor_classification: Optional[str] = Query(
        None,
        description="Filter matched sponsors to only include particular types of sponsorships.",
    ),
    stage_group: List[StageGroup] = Query(
        [],
        description=(
            "BROKER-539: only bills whose stored stage_group is any of the given values "
            "(introduced, committee, passed_one, passed_both, law, failed); repeat the parameter "
            "to give several. A bill the stage fill has not reached (stage_group NULL) never "
            "matches; without the parameter nothing changes. An unknown value is a 422."
        ),
    ),
    q: Optional[str] = Query(None, description="Filter by full text search term."),
    include: List[BillInclude] = Query(
        [], description="Additional information to include in response."
    ),
    db: SessionLocal = Depends(get_db),
    pagination: BillPagination = Depends(),
    auth: str = Depends(apikey_auth),
):
    """
    Search for bills matching given criteria.

    Must either specify a jurisdiction or a full text query (q).  Additional parameters will
    futher restrict bills returned.
    """
    query = base_query(db)

    if sort == BillSortOption.updated_asc:
        query = query.order_by(models.Bill.updated_at)
    elif sort == BillSortOption.updated_desc:
        query = query.order_by(desc(models.Bill.updated_at))
    elif sort == BillSortOption.first_action_asc:
        query = query.order_by(nullslast(models.Bill.first_action_date))
    elif sort == BillSortOption.first_action_desc:
        query = query.order_by(nullslast(desc(models.Bill.first_action_date)))
    elif sort == BillSortOption.latest_action_asc:
        # OPEN-629: oldest action first, bills with no action date last (as in the newest-first
        # order), and Bill.id breaks ties so paging an unchanged list is stable. Served by the
        # table's ascending latest_action index (measured 2026-11-17 on the Mac copy: 2 ms for the
        # first page of 50, 85 ms 40,000 bills deep), so it needs no index of its own.
        query = query.order_by(
            nullslast(models.Bill.latest_action_date), models.Bill.id
        )
    elif sort == BillSortOption.latest_action_desc:
        # OPEN-469: newest action first, bills with no action date last. Bill.id breaks ties so many
        # bills sharing a day come back in a fixed order, and paging an unchanged list is stable.
        query = query.order_by(
            nullslast(desc(models.Bill.latest_action_date)), models.Bill.id
        )
    elif sort in (BillSortOption.stage_asc, BillSortOption.stage_desc):
        # NEXT-257: "Earliest stage" / "Furthest along": the stored stage_number (1 Introduced ... 6 Signed into law).
        # NULLS LAST in BOTH directions: a bill the stage fill has not reached, and Failed / Vetoed (stage_number is
        # NULL by design), come after every numbered stage. Ties by newest action, then Bill.id, so paging an
        # unchanged list is stable (as for the latest-action orders). Giving Failed its own bucket is one CASE here.
        stage_number = (
            models.Bill.stage_number
            if sort == BillSortOption.stage_asc
            else desc(models.Bill.stage_number)
        )
        query = query.order_by(
            nullslast(stage_number),
            nullslast(desc(models.Bill.latest_action_date)),
            models.Bill.id,
        )
    elif sort in (BillSortOption.bill_number_asc, BillSortOption.bill_number_desc):
        # NEXT-257: natural bill-number order, see _bill_number_keys. The prefix is NULL for an identifier with no
        # letter prefix: NULLS LAST in both directions. Bill.id ends the order so paging stays stable.
        # (not named `identifier`: that is this function's query parameter, read again below)
        prefix, runs, whole = _bill_number_keys()
        if sort == BillSortOption.bill_number_asc:
            keys = (nullslast(prefix), runs, whole)
        else:
            keys = (nullslast(desc(prefix)), desc(runs), desc(whole))
        query = query.order_by(*keys, models.Bill.id)
    else:
        raise HTTPException(500, "Unknown sort option, this shouldn't happen!")

    if jurisdiction:
        query = query.filter(
            jurisdiction_filter(
                jurisdiction, jid_field=models.LegislativeSession.jurisdiction_id
            )
        )
    if session:
        if not jurisdiction:
            raise HTTPException(
                400, "filtering by session requires a jurisdiction parameter as well"
            )
        query = query.filter(models.LegislativeSession.identifier == session)
    if chamber:
        query = query.filter(models.Organization.classification == chamber)
    if identifier:
        if len(identifier) > 20:
            raise HTTPException(
                400,
                "can only provide up to 20 identifiers in one request",
            )
        identifiers = [fix_bill_id(bill_id).upper() for bill_id in identifier]
        query = query.filter(models.Bill.identifier.in_(identifiers))
    if classification:
        query = query.filter(models.Bill.classification.any(classification))
    if stage_group:
        query = query.filter(
            models.Bill.stage_group.in_([group.value for group in stage_group])
        )
    if bill_types_only:
        query = query.filter(is_bill_type_clause(models.Bill.classification))
    if bill_types_only or exclude_introduced_drafts:
        query = query.filter(is_not_introduced_draft_clause(models))
    if subject:
        query = query.filter(models.Bill.subject.contains(subject))
    if sponsor:
        # need to join this way, or sqlalchemy will try to join via from_organization
        query = query.join(models.Bill.sponsorships)
        if sponsor.startswith("ocd-person/"):
            query = query.filter(models.BillSponsorship.person_id == sponsor)
        else:
            query = query.filter(models.BillSponsorship.name == sponsor)
    if sponsor_classification:
        if not sponsor:
            raise HTTPException(
                400,
                "filtering by sponsor_classification requires sponsor parameter as well",
            )
        query = query.filter(
            models.BillSponsorship.classification == sponsor_classification
        )
    try:
        if updated_since:
            query = query.filter(
                models.Bill.updated_at >= datetime.datetime.fromisoformat(updated_since)
            )
        if created_since:
            query = query.filter(
                models.Bill.created_at >= datetime.datetime.fromisoformat(created_since)
            )
        if document_updated_since:
            # SYNC-65: an `in_(subquery)` rather than a join+distinct -- a bill can have
            # several matching BillVersionDocument rows (one per archived file), and a join
            # would return one duplicate Bill row per match. The subquery form filters
            # Bill.id membership without ever widening the row count.
            document_cutoff = datetime.datetime.fromisoformat(document_updated_since)
            query = query.filter(
                models.Bill.id.in_(
                    db.query(models.BillVersionDocument.bill_id).filter(
                        models.BillVersionDocument.updated_at >= document_cutoff
                    )
                )
            )
        if vote_updated_since:
            # OPEN-377: same shape as document_updated_since -- an `in_(subquery)`, so a bill
            # with several matching vote events is returned once.
            vote_cutoff = datetime.datetime.fromisoformat(vote_updated_since)
            query = query.filter(
                models.Bill.id.in_(
                    db.query(models.VoteEvent.bill_id).filter(
                        models.VoteEvent.updated_at >= vote_cutoff
                    )
                )
            )
    except ValueError:
        raise HTTPException(
            400,
            "datetime must be in ISO-8601 format, try YYYY-MM-DD or YYYY-MM-DDTHH:MM:SS",
        )

    if action_since:
        query = query.filter(models.Bill.latest_action_date >= action_since)
    if q:
        if _likely_bill_id.match(q):
            query = query.filter(
                func.upper(models.Bill.identifier) == fix_bill_id(q).upper()
            )
        else:
            query = query.join(models.SearchableBill).filter(
                models.SearchableBill.search_vector.op("@@")(
                    func.websearch_to_tsquery("english", q)
                )
            )

    # OPEN-469: the all-jurisdictions browse is allowed only in latest-action order, newest
    # first or (OPEN-629) oldest first
    # (the default order still needs a jurisdiction or q, as before)
    if not q and not jurisdiction and sort not in ALL_JURISDICTIONS_SORTS:
        raise HTTPException(400, "either 'jurisdiction' or 'q' required")

    # handle includes

    resp = pagination.paginate(query, includes=include)

    return resp


@router.get(
    # we have to use the Starlette path type to allow slashes here
    "/bills/ocd-bill/{openstates_bill_id}",
    response_model=Bill,
    response_model_exclude_none=True,
    tags=["bills"],
)
async def bill_detail_by_id(
    openstates_bill_id: str,
    include: List[BillInclude] = Query([]),
    db: SessionLocal = Depends(get_db),
    auth: str = Depends(apikey_auth),
):
    """Obtain bill information by internal ID in the format ocd-bill/*uuid*."""
    query = base_query(db).filter(models.Bill.id == "ocd-bill/" + openstates_bill_id)
    return BillPagination.detail(query, includes=include)


@router.get(
    # we have to use the Starlette path type to allow slashes here
    "/bills/{jurisdiction}/{session}/{bill_id}",
    response_model=Bill,
    response_model_exclude_none=True,
    tags=["bills"],
)
async def bill_detail(
    jurisdiction: str,
    session: str,
    bill_id: str,
    include: List[BillInclude] = Query([]),
    db: SessionLocal = Depends(get_db),
    auth: str = Depends(apikey_auth),
):
    """Obtain bill information based on (state, session, bill_id)."""
    query = base_query(db).filter(
        models.Bill.identifier == fix_bill_id(bill_id).upper(),
        models.LegislativeSession.identifier == session,
        jurisdiction_filter(
            jurisdiction, jid_field=models.LegislativeSession.jurisdiction_id
        ),
    )
    return BillPagination.detail(query, includes=include)
