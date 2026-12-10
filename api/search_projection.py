"""ddp_bill_search -- the enterprise-search bill projection (PLAN-enterprise-search.md §4.5).

A DDP-owned, derived table: one row per bill, rebuildable at any time from opencivicdata_bill,
opencivicdata_billabstract and ddp_bill_version_document. It exists because api-v3's own free-text
path (`/bills?q=`, backed by opencivicdata_searchablebill) is empty on DDP's databases and cannot
rank, tolerate typos or complete a prefix. Nothing here writes to an upstream table.

Created with plain SQL (CREATE ... IF NOT EXISTS) rather than an openstates-core Django migration:
migrations added to that fork risk number collisions with upstream's own (see ddp-open-states
PRIMITIVES.md, "Why not a database table"), and api-v3 already owns DDP-only side tables by the
same route (start-os-api.sh's bulk_dataexport ensure step).

Freshness invariant (PLAN-enterprise-search.md 4.5.3): a row is stale when its bill's or any of its
archived documents' `updated_at` is newer than the row's `source_updated_at`. Abstracts, other titles,
subjects and the originating chamber are only ever changed by openstates-core's importer, which also saves the
bill (advancing `Bill.updated_at`); any other writer must touch `opencivicdata_bill.updated_at`, or be
followed by `python -m api.search_projection refresh --full --jurisdiction <x>`.
"""
import time
from typing import Dict, Optional

from sqlalchemy import text
from sqlalchemy.engine import Connection

from .bill_version_flag import flag_column_present
from .document_choice import preferred_document
from .version_text import TEXT_HEAD_CHARS, text_states
from openstates.utils.version_ordering import (
    STAGE_UNKNOWN,
    origin_chamber,
    version_sort_key,
    version_stage,
)

# Measured 2026-09-29: the largest archived document is 7.0M characters and still parses
# (253 KB of tsvector, far under Postgres' 1 MB limit). The cap bounds build time, not
# correctness: to_tsvector runs at roughly 4 MB/s on the Mac Studio.
TEXT_CAP_CHARS = 1_000_000

# One SQL statement never processes more than this many characters of bill text (~1 s at the
# measured 4 MB/s), however many bills are stale: 200 bills of federal omnibus text would otherwise
# be one statement of a minute or more, and the time budget below is only checked between statements.
MAX_CHARS_PER_STATEMENT = 4_000_000
# Hard ceiling per transaction: a 20 s soft budget plus one statement stays under the 60 s client timeout.
STATEMENT_TIMEOUT_MS = 30_000


def _lock_key(jurisdiction_id: str) -> str:
    """Advisory-lock key serialising refreshes of the SAME jurisdiction (a second caller gets `busy`
    instead of duplicating the work). Different jurisdictions hold different locks, so concurrent
    archive hooks never skip each other; an all-jurisdictions refresh takes each jurisdiction's lock
    in turn (see refresh_batch), so there is no separate global lock."""
    return "ddp_bill_search_refresh:" + jurisdiction_id


# The columns the query code relies on. Schema changes are appended to DDL_STATEMENTS as idempotent
# `ALTER TABLE ... ADD COLUMN IF NOT EXISTS` lines, so an older table converges; ensure_schema then
# refuses to continue if a table still lacks one of these (e.g. a prototype table from an earlier build).
EXPECTED_COLUMNS = {
    "bill_id",
    "jurisdiction_id",
    "session_identifier",
    "identifier",
    "identifier_norm",
    "title",
    "alt_titles",
    "chamber",
    "latest_action_date",
    "latest_action_description",
    "fts",
    "source_updated_at",
    "refreshed_at",
}

EXPECTED_INDEXES = {
    "ddp_bill_search_fts_idx",
    "ddp_bill_search_title_idx",
    "ddp_bill_search_alt_titles_idx",
    "ddp_bill_search_ident_idx",
    "ddp_bill_search_juris_idx",
}

DDL_STATEMENTS = [
    "CREATE EXTENSION IF NOT EXISTS pg_trgm",
    """
    CREATE TABLE IF NOT EXISTS ddp_bill_search (
        bill_id             varchar PRIMARY KEY REFERENCES opencivicdata_bill(id) ON DELETE CASCADE,
        jurisdiction_id     varchar     NOT NULL,
        session_identifier  varchar     NOT NULL,
        identifier          varchar     NOT NULL,
        identifier_norm     varchar     NOT NULL,
        title               text        NOT NULL,
        alt_titles          text        NOT NULL DEFAULT '',
        chamber             varchar,
        latest_action_date  varchar,
        latest_action_description text,
        fts                 tsvector    NOT NULL,
        source_updated_at   timestamptz NOT NULL,
        refreshed_at        timestamptz NOT NULL DEFAULT now()
    )
    """,
    # OPEN-457: the bill's other titles (opencivicdata_billtitle), newline-separated, so a search for a title the
    # authors gave the bill ("One Big Beautiful Bill Act") finds it. Older tables converge here; a row built
    # before this column existed reads '' until the projection is rebuilt (`refresh --full`).
    "ALTER TABLE ddp_bill_search ADD COLUMN IF NOT EXISTS alt_titles text NOT NULL DEFAULT ''",
    "CREATE INDEX IF NOT EXISTS ddp_bill_search_fts_idx   ON ddp_bill_search USING gin (fts)",
    "CREATE INDEX IF NOT EXISTS ddp_bill_search_title_idx ON ddp_bill_search USING gin (title gin_trgm_ops)",
    "CREATE INDEX IF NOT EXISTS ddp_bill_search_alt_titles_idx ON ddp_bill_search USING gin (alt_titles gin_trgm_ops)",
    "CREATE INDEX IF NOT EXISTS ddp_bill_search_ident_idx ON ddp_bill_search (identifier_norm varchar_pattern_ops)",
    "CREATE INDEX IF NOT EXISTS ddp_bill_search_juris_idx ON ddp_bill_search (jurisdiction_id)",
]

# OPEN-484: GET /bills?sort=latest_action_desc (bills.py, OPEN-469) orders by "latest_action_date DESC NULLS LAST,
# id". The table's own index, opencivicdata_bill_latest_action_idx, is ascending with no id, so Postgres cannot use it
# for that order and reads and sorts every bill for each page (about 39 ms of the page query on the 87,489-bill dev
# copy; 0.17 ms with this index). This index matches the order.
# It is deliberately NOT in DDL_STATEMENTS: ensure_schema runs before every refresh, and even CREATE INDEX IF NOT
# EXISTS takes a lock on the bill table before it notices the index is there. It is made only by
# `ensure --bill-list-index`, an explicit request, never by a plain `ensure` (other deploys run that); an instance that
# never ran it keeps the old, slower plan and the same answers.
BILL_LIST_ORDER_INDEX = "opencivicdata_bill_latest_action_desc_idx"
BILL_LIST_ORDER_INDEX_SQL = (
    f"CREATE INDEX {BILL_LIST_ORDER_INDEX} "
    "ON opencivicdata_bill (latest_action_date DESC NULLS LAST, id)"
)
# CREATE INDEX (not CONCURRENTLY) first waits for writers already on the bill table, and every writer that arrives
# meanwhile queues behind it. This timeout bounds only that WAIT: give up after this long rather than hold them, and the
# operator reruns it when no import is writing. It does not bound the build itself, which blocks writes to the bill
# table for as long as it takes (about 0.1 s on the 87,489-bill Mac copy; the prod agent records the real time).
BILL_LIST_ORDER_INDEX_LOCK_TIMEOUT_MS = 5000


def ensure_bill_list_order_index(
    conn: Connection, lock_timeout_ms: int = BILL_LIST_ORDER_INDEX_LOCK_TIMEOUT_MS
) -> bool:
    """Create the newest-action index on opencivicdata_bill if it is missing. True when it was created by this call.
    The check comes first, so a second run takes no lock on the bill table. Raises (nothing created) when the table
    lock is not granted within lock_timeout_ms."""
    with conn.begin():
        present = conn.execute(
            text(
                "SELECT 1 FROM pg_indexes "
                "WHERE tablename = 'opencivicdata_bill' AND schemaname = current_schema() AND indexname = :name"
            ),
            {"name": BILL_LIST_ORDER_INDEX},
        ).scalar()
        if present:
            return False
        conn.execute(text(f"SET LOCAL lock_timeout = {int(lock_timeout_ms)}"))
        conn.execute(text(BILL_LIST_ORDER_INDEX_SQL))
    return True


# A bill needs (re)building when it has no row, or its own row or any archived document is newer
# than the newest input the projection last saw (source_updated_at).
_STALE_FROM_WHERE = """
    FROM opencivicdata_bill b
    JOIN opencivicdata_legislativesession sess ON sess.id = b.legislative_session_id
    LEFT JOIN ddp_bill_search s ON s.bill_id = b.id
    WHERE (CAST(:jurisdiction_id AS varchar) IS NULL OR sess.jurisdiction_id = :jurisdiction_id)
      AND (
            s.bill_id IS NULL
         OR b.updated_at > s.source_updated_at
         OR EXISTS (SELECT 1 FROM ddp_bill_version_document d
                    WHERE d.bill_id = b.id AND d.updated_at > s.source_updated_at)
      )
"""
STALE_SQL = text("SELECT b.id " + _STALE_FROM_WHERE + " ORDER BY b.id LIMIT :limit")
STALE_COUNT_SQL = text("SELECT count(*) " + _STALE_FROM_WHERE)

_DOCS_SQL = """
    SELECT d.id, d.bill_id, d.version_note, d.version_date, d.media_type,
           char_length(d.raw_text) AS n_chars, d.source_url, b.identifier, j.name,
           CASE WHEN j.name = ANY(CAST(:text_states AS varchar[])) THEN left(d.raw_text, :text_head) END
    FROM ddp_bill_version_document d
    JOIN opencivicdata_bill b ON b.id = d.bill_id
    JOIN opencivicdata_legislativesession sess ON sess.id = b.legislative_session_id
    JOIN opencivicdata_jurisdiction j ON j.id = sess.jurisdiction_id
    WHERE d.bill_id = ANY(:bill_ids) AND NOT d.is_error AND d.raw_text ~ '[^[:space:]]'
"""
# Whitespace-only text is not text (OPEN-365), the bill page's test too, so a blank row of a preferred
# format never takes the index's place from the format the bill page shows (OPEN-533).
DOCS_SQL = text(_DOCS_SQL)
# OPEN-422: the archiver's own answer (NULL = not decided yet, so it stays a candidate), used only
# when the database has the column (api/bill_version_flag.py). Same rule as the bill detail: a
# version whose saved documents include one flagged False is not a bill version, so its other
# formats are skipped too (the flag comes from the note, so a mix only exists while a recompute
# is part-way).
DOCS_SQL_SKIPPING_FLAGGED = text(
    _DOCS_SQL
    + """    AND d.is_bill_version IS NOT FALSE
    AND NOT EXISTS (
        SELECT 1 FROM ddp_bill_version_document f
        WHERE f.bill_id = d.bill_id AND f.version_note = d.version_note
          AND f.version_date = d.version_date
          AND NOT f.is_error AND f.is_bill_version IS FALSE)
"""
)

# One set-based upsert per batch. `doc_id` is the stage-chosen archived document for the bill
# (NULL when there is no usable archived text, leaving the C-weight component empty).
UPSERT_SQL = text(
    """
    INSERT INTO ddp_bill_search AS t
        (bill_id, jurisdiction_id, session_identifier, identifier, identifier_norm, title, alt_titles,
         chamber, latest_action_date, latest_action_description, fts, source_updated_at, refreshed_at)
    SELECT b.id, sess.jurisdiction_id, sess.identifier, b.identifier,
           upper(regexp_replace(b.identifier, '[\\s-]', '', 'g')),
           coalesce(b.title, ''),
           alt.titles,
           org.classification, b.latest_action_date, b.latest_action_description,
           setweight(to_tsvector('english', coalesce(b.title, '') || ' ' || alt.titles), 'A')
             || setweight(to_tsvector('english',
                    coalesce((SELECT string_agg(a.abstract, ' ') FROM opencivicdata_billabstract a
                              WHERE a.bill_id = b.id), '')
                    || ' ' || coalesce(array_to_string(b.subject, ' '), '')), 'B')
             || setweight(to_tsvector('english',
                    coalesce((SELECT left(d.raw_text, :cap) FROM ddp_bill_version_document d
                              WHERE d.id = p.doc_id), '')), 'C'),
           greatest(b.updated_at,
                    coalesce((SELECT max(d2.updated_at) FROM ddp_bill_version_document d2
                              WHERE d2.bill_id = b.id), b.updated_at)),
           now()
    FROM unnest(CAST(:bill_ids AS varchar[]), CAST(:doc_ids AS int[])) AS p(bill_id, doc_id)
    JOIN opencivicdata_bill b ON b.id = p.bill_id
    JOIN opencivicdata_legislativesession sess ON sess.id = b.legislative_session_id
    LEFT JOIN opencivicdata_organization org ON org.id = b.from_organization_id
    LEFT JOIN LATERAL (
        SELECT coalesce(string_agg(x.title, E'\\n' ORDER BY x.title), '') AS titles
        FROM (SELECT DISTINCT t.title FROM opencivicdata_billtitle t
              WHERE t.bill_id = b.id AND coalesce(t.title, '') <> '' AND t.title <> coalesce(b.title, '')) x
    ) alt ON true
    ON CONFLICT (bill_id) DO UPDATE SET
        jurisdiction_id = EXCLUDED.jurisdiction_id,
        session_identifier = EXCLUDED.session_identifier,
        identifier = EXCLUDED.identifier, identifier_norm = EXCLUDED.identifier_norm,
        title = EXCLUDED.title, alt_titles = EXCLUDED.alt_titles, chamber = EXCLUDED.chamber,
        latest_action_date = EXCLUDED.latest_action_date,
        latest_action_description = EXCLUDED.latest_action_description, fts = EXCLUDED.fts,
        source_updated_at = EXCLUDED.source_updated_at,
        refreshed_at = EXCLUDED.refreshed_at
"""
)

# The FK's ON DELETE CASCADE does not fire for rows deleted by logical-replication apply
# (session_replication_role = replica), so orphans are swept explicitly, not trusted away.
ORPHAN_SQL = text(
    """
    DELETE FROM ddp_bill_search s
    WHERE (CAST(:jurisdiction_id AS varchar) IS NULL OR s.jurisdiction_id = :jurisdiction_id)
      AND NOT EXISTS (SELECT 1 FROM opencivicdata_bill b WHERE b.id = s.bill_id)
"""
)


def ensure_schema(conn: Connection) -> None:
    """Idempotent; safe to call on every boot and before every refresh. Raises if the table exists
    but lacks a column the query code relies on (`CREATE TABLE IF NOT EXISTS` alone would accept it)."""
    with conn.begin():
        for statement in DDL_STATEMENTS:
            conn.execute(text(statement))
        present = {
            r[0]
            for r in conn.execute(
                text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = 'ddp_bill_search' AND table_schema = current_schema()"
                )
            )
        }
    missing = EXPECTED_COLUMNS - present
    if not missing:
        with conn.begin():
            fts_type = conn.execute(
                text(
                    "SELECT data_type FROM information_schema.columns "
                    "WHERE table_name = 'ddp_bill_search' AND table_schema = current_schema() "
                    "AND column_name = 'fts'"
                )
            ).scalar()
            indexes = {
                r[0]
                for r in conn.execute(
                    text(
                        "SELECT indexname FROM pg_indexes "
                        "WHERE tablename = 'ddp_bill_search' AND schemaname = current_schema()"
                    )
                )
            }
        if fts_type != "tsvector" or not EXPECTED_INDEXES <= indexes:
            raise RuntimeError(
                f"ddp_bill_search has fts type {fts_type!r} and indexes {sorted(indexes)}; "
                f"expected tsvector and {sorted(EXPECTED_INDEXES)}"
            )
    if missing:
        raise RuntimeError(
            f"ddp_bill_search is missing columns {sorted(missing)}; add an ALTER to DDL_STATEMENTS"
        )


def pick_current_docs(rows) -> Dict[str, int]:
    """bill_id -> id of the current version's archived document.

    The version: same rule as BillPagination.postprocess_includes -- drop STAGE_UNKNOWN notes, order
    by version_sort_key (never DB row order or BillVersion.date, blank for most jurisdictions), take
    the last. The document within it: document_choice.preferred_document(), the bill page's own rule
    (XML, then OpenDocument, then PDF, then anything else; OPEN-533), so search indexes the text the
    bill page shows -- for Pennsylvania the OpenDocument printing, struck-out words left out.
    """
    # A version's number comes from all of its documents (the PDF carries it, an HTML twin may
    # not), so both documents of one version sort alike. Rows without a URL column (tests) have none.
    # OPEN-577: the jurisdiction's name (the ninth column) goes to version_sort_key as the bill page
    # passes it, so a state core orders by date first (Alabama, OPEN-569) is ranked alike here.
    urls_by_version: Dict[tuple, list] = {}
    origin_by_bill: Dict[str, Optional[str]] = {}
    jurisdiction_by_bill: Dict[str, Optional[str]] = {}
    text_by_version: Dict[tuple, tuple] = {}  # version -> (doc id, opening text)
    for doc_id, bill_id, note, date, media_type, _n_chars, *rest in rows:
        urls_by_version.setdefault((bill_id, note or "", date or ""), []).append(
            rest[0] if rest else None
        )
        if len(rest) > 1:
            origin_by_bill[bill_id] = origin_chamber(rest[1])
        if len(rest) > 2:
            jurisdiction_by_bill[bill_id] = rest[2]
        # OPEN-1498: the opening of the page text, read only for a state that reads its stage from it (else NULL).
        # A version with several documents takes the newest one's, whatever the row order (the tie rule below).
        if len(rest) > 3 and rest[3]:
            key = (bill_id, note or "", date or "")
            if key not in text_by_version or doc_id > text_by_version[key][0]:
                text_by_version[key] = (doc_id, rest[3])
    docs_by_version: Dict[tuple, list] = {}
    for doc_id, bill_id, note, date, media_type, _n_chars, *rest in rows:
        # OPEN-1414: the state-aware reading, as the bill page reads it (and as version_sort_key below does).
        if (
            version_stage(
                jurisdiction_by_bill.get(bill_id),
                note or "",
                text_by_version.get((bill_id, note or "", date or ""), (None, None))[1],
            )[0]
            == STAGE_UNKNOWN
        ):
            continue
        docs_by_version.setdefault((bill_id, note or "", date or ""), []).append(
            (doc_id, media_type, rest[0] if rest else None)
        )
    current: Dict[str, tuple] = {}
    for version, docs in docs_by_version.items():
        bill_id, note, date = version
        # Two versions that tie on the sort key resolve to the one holding the newest document,
        # so the answer never depends on row order.
        rank = (
            version_sort_key(
                note,
                date,
                urls_by_version[version],
                origin_by_bill.get(bill_id),
                jurisdiction_by_bill.get(bill_id),
                text_by_version.get(version, (None, None))[1],
            ),
            max(d[0] for d in docs),
        )
        if bill_id not in current or rank > current[bill_id][0]:
            current[bill_id] = (rank, docs)
    picks: Dict[str, int] = {}
    for bill_id, (_rank, docs) in current.items():
        # Sorted by id first: preferred_document's URL sort is stable, so rows without a URL
        # (tests) resolve to the highest id within a media type.
        docs.sort(key=lambda d: d[0])
        picks[bill_id] = preferred_document(
            docs, media_type=lambda d: d[1], source_url=lambda d: d[2] or ""
        )[0]
    return picks


def invalidate_all(conn: Connection, jurisdiction_id: Optional[str] = None) -> int:
    """--full rebuild: mark rows stale instead of looping over a 'full' predicate, so an
    interrupted rebuild resumes where it stopped and re-running it afterwards costs nothing."""
    with conn.begin():
        return conn.execute(
            text(
                """
                UPDATE ddp_bill_search SET source_updated_at = 'epoch'
                WHERE CAST(:j AS varchar) IS NULL OR jurisdiction_id = :j
            """
            ),
            {"j": jurisdiction_id},
        ).rowcount


def _within_text_budget(ids, picks, chars_by_doc) -> list:
    """The prefix of `ids` whose chosen documents total at most MAX_CHARS_PER_STATEMENT of text
    (always at least one bill, so a single huge document still makes progress)."""
    chosen, total = [], 0
    for bill_id in ids:
        n = min(chars_by_doc.get(picks.get(bill_id), 0), TEXT_CAP_CHARS)
        if chosen and total + n > MAX_CHARS_PER_STATEMENT:
            break
        chosen.append(bill_id)
        total += n
    return chosen


def _refresh_one(
    conn: Connection,
    jurisdiction_id: str,
    limit: int = 200,
    time_budget_s: float = 20.0,
) -> dict:
    """Refresh stale bills, at most `limit` per statement (and MAX_CHARS_PER_STATEMENT of text per
    statement), stopping between statements once `time_budget_s` is spent. Returns {"refreshed",
    "with_text", "orphans_removed", "more", "busy"}; a caller loops while `more`.

    Bounded on purpose: this runs inside a web request (POST /ddp/search/refresh). Each statement is
    capped by text volume, so the budget -- checked between statements -- really does bound the call
    to roughly the budget plus one short statement. The stale predicate is the cursor, so the next call
    simply continues. `conn` must be a dedicated connection (engine.connect()), because the
    session-level advisory lock that serialises same-jurisdiction refreshes lives and dies with it.
    """
    started = time.monotonic()
    key = _lock_key(jurisdiction_id)
    with conn.begin():
        locked = conn.execute(
            text("SELECT pg_try_advisory_lock(hashtext(:k))"), {"k": key}
        ).scalar()
    if not locked:
        return {
            "refreshed": 0,
            "with_text": 0,
            "orphans_removed": 0,
            "more": False,
            "busy": True,
        }
    refreshed = with_text = orphans = 0
    more = False
    try:
        ensure_schema(conn)
        # Its own short transaction: the first check queries the catalog, and a transaction left
        # open would make the REPEATABLE READ statement below fail.
        with conn.begin():
            flagged_docs_known = flag_column_present(conn)
        docs_sql = DOCS_SQL_SKIPPING_FLAGGED if flagged_docs_known else DOCS_SQL
        while True:
            with conn.begin():
                # One snapshot for choosing documents and for the upsert's own reads (including the
                # source_updated_at watermark it stores): a document written between the two statements
                # keeps a newer updated_at than the watermark, so the next pass rebuilds that bill
                # instead of the projection recording a state it never indexed. Must be the first statement.
                conn.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
                conn.execute(
                    text(f"SET LOCAL statement_timeout = {STATEMENT_TIMEOUT_MS}")
                )
                ids = [
                    r[0]
                    for r in conn.execute(
                        STALE_SQL, {"jurisdiction_id": jurisdiction_id, "limit": limit}
                    ).fetchall()
                ]
                if not ids:
                    break
                doc_rows = conn.execute(
                    docs_sql,
                    {
                        "bill_ids": ids,
                        "text_states": text_states(),
                        "text_head": TEXT_HEAD_CHARS,
                    },
                ).fetchall()
                picks = pick_current_docs(doc_rows)
                chars_by_doc = {r[0]: r[5] for r in doc_rows}
                taken = _within_text_budget(ids, picks, chars_by_doc)
                doc_ids = [picks.get(i) for i in taken]
                conn.execute(
                    UPSERT_SQL,
                    {"bill_ids": taken, "doc_ids": doc_ids, "cap": TEXT_CAP_CHARS},
                )
            refreshed += len(taken)
            with_text += sum(1 for d in doc_ids if d is not None)
            if len(taken) == len(ids) and len(ids) < limit:
                break  # drained: everything stale fit in this statement and there was less than a full batch
            if time.monotonic() - started >= time_budget_s:
                more = (
                    True  # budget spent with work possibly left: the caller continues
                )
                break
        if not more:
            with conn.begin():
                orphans = conn.execute(
                    ORPHAN_SQL, {"jurisdiction_id": jurisdiction_id}
                ).rowcount
        return {
            "refreshed": refreshed,
            "with_text": with_text,
            "orphans_removed": orphans,
            "more": more,
            "busy": False,
        }
    finally:
        with conn.begin():
            conn.execute(text("SELECT pg_advisory_unlock(hashtext(:k))"), {"k": key})


JURISDICTIONS_SQL = text(
    """
    SELECT jurisdiction_id FROM opencivicdata_legislativesession
    UNION SELECT jurisdiction_id FROM ddp_bill_search
"""
)


def refresh_batch(
    conn: Connection,
    jurisdiction_id: Optional[str] = None,
    limit: int = 200,
    time_budget_s: float = 20.0,
) -> dict:
    """Refresh one jurisdiction, or (jurisdiction_id=None) every jurisdiction in turn.

    There is deliberately no separate "global" lock: an all-jurisdictions refresh is just the scoped
    refresh run for each jurisdiction, taking that jurisdiction's own lock, so it can never process a
    row concurrently with a scoped refresh. A jurisdiction whose lock is held is skipped and reported
    (`busy: true`, so the caller retries). The scheduled path (ddp-sync) always passes a jurisdiction;
    the unscoped form is for operators."""
    if jurisdiction_id is not None:
        return _refresh_one(conn, jurisdiction_id, limit, time_budget_s)
    started = time.monotonic()
    with conn.begin():
        jids = sorted(r[0] for r in conn.execute(JURISDICTIONS_SQL))
    total = {
        "refreshed": 0,
        "with_text": 0,
        "orphans_removed": 0,
        "more": False,
        "busy": False,
    }
    for i, jid in enumerate(jids):
        remaining = time_budget_s - (time.monotonic() - started)
        if remaining <= 0:
            total["more"] = True  # jurisdictions left unvisited: the caller continues
            break
        part = _refresh_one(conn, jid, limit, remaining)
        for k in ("refreshed", "with_text", "orphans_removed"):
            total[k] += part[k]
        total["more"] = total["more"] or part["more"]
        total["busy"] = total["busy"] or part["busy"]
    return total


def stale_count(conn: Connection, jurisdiction_id: Optional[str] = None) -> int:
    """How many bills the next refresh would rebuild (the --dry-run number)."""
    with conn.begin():
        return conn.execute(
            STALE_COUNT_SQL, {"jurisdiction_id": jurisdiction_id}
        ).scalar()


def _cli(argv=None) -> int:
    """python -m api.search_projection ensure|refresh [--jurisdiction fl] [--full] [--dry-run] [--bill-list-index]

    Operator entry point (Mac boot script, RDS host runbook, manual repair). The scheduled path
    is POST /ddp/search/refresh, driven by ddp-sync."""
    import argparse

    from openstates.metadata import lookup

    from .db import engine

    ap = argparse.ArgumentParser(prog="python -m api.search_projection")
    ap.add_argument("command", choices=["ensure", "refresh"])
    ap.add_argument("--jurisdiction")
    ap.add_argument(
        "--bill-list-index",
        action="store_true",
        help="with `ensure`: also create the newest-action index on opencivicdata_bill (OPEN-484)",
    )
    ap.add_argument(
        "--full", action="store_true", help="mark every row stale, then refresh"
    )
    ap.add_argument(
        "--dry-run", action="store_true", help="print how many bills would be rebuilt"
    )
    args = ap.parse_args(argv)
    if args.bill_list_index and args.command != "ensure":
        ap.error("--bill-list-index only works with the `ensure` command")
    jid = (
        lookup(abbr=args.jurisdiction.lower()).jurisdiction_id
        if args.jurisdiction
        else None
    )
    started = time.monotonic()
    with engine.connect() as conn:
        ensure_schema(conn)
        if args.command == "ensure":
            print("=== BILL SEARCH ENSURE: ddp_bill_search present ===")
            if args.bill_list_index:
                created = ensure_bill_list_order_index(conn)
                print(
                    f"=== BILL LIST ENSURE: {BILL_LIST_ORDER_INDEX} "
                    f"{'created' if created else 'already present'} ==="
                )
            return 0
        if args.dry_run:
            print(
                f"=== BILL SEARCH REFRESH (dry-run): {args.jurisdiction or 'all'} | "
                f"would_refresh={stale_count(conn, jid)} ==="
            )
            return 0
        if args.full:
            invalidate_all(conn, jid)
        totals = {"refreshed": 0, "with_text": 0, "orphans_removed": 0}
        while True:
            batch = refresh_batch(
                conn, jurisdiction_id=jid, limit=500, time_budget_s=1e9
            )
            if batch["busy"]:
                print("=== BILL SEARCH REFRESH: another refresh holds the lock ===")
                return 1
            for k in totals:
                totals[k] += batch[k]
            if not batch["more"]:
                break
        print(
            f"=== BILL SEARCH REFRESH: {args.jurisdiction or 'all'} | "
            f"mode={'full' if args.full else 'incremental'} | refreshed={totals['refreshed']} | "
            f"with_text={totals['with_text']} | orphans_removed={totals['orphans_removed']} | "
            f"seconds={time.monotonic() - started:.1f} ==="
        )
    return 0


if __name__ == "__main__":
    import sys

    sys.exit(_cli())
