"""DDP enterprise-search endpoints over the ddp-openstates database
(PLAN-enterprise-search.md §6.2). Mounted at /ddp/search/*; ddp-api's /openstates/* catch-all proxy
forwards these with no ddp-api change.

Read-only except POST /refresh, which only ever rebuilds the derived ddp_bill_search table.
"""
import re
import time
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from openstates.metadata import lookup
from sqlalchemy import text
from sqlalchemy.orm import Session

from . import search_projection
from . import bill_types
from .bill_types import (
    BILL_TYPES,
    EXCLUDE_INTRODUCED_DRAFTS_HELP,
    SQL_IS_BILL_TYPE,
    SQL_IS_NOT_INTRODUCED_DRAFT,
)
from .auth import apikey_auth
from .schemas import StageGroup
from .db import engine, get_db

router = APIRouter(prefix="/ddp/search", tags=["ddp-search"])

MAX_QUERY_CHARS = 200
MAX_LIMIT = 100  # the broker asks each leg for a 100-candidate window (PLAN §6.1)
MAX_HYDRATE_IDS = 50  # one results page
# Measured 2026-09-29 on 75,805 real bills: title word_similarity at 0.5 returns "Medicaid
# Expansion" bills for the misspelling "medicade expansion" (0.73) in ~14 ms. Tune against the
# judged set (PLAN §9) before treating 0.5 as final.
WORD_SIMILARITY_THRESHOLD = "0.5"

# Whether a query could be a bill number, which decides if the exact tier (and suggest's prefix lookup)
# is tried. The gate is deliberately generous: all it gates is one indexed equality lookup, so a false
# positive costs a cheap empty query and a false negative hides a bill that exists (OPEN-316). Shapes
# surveyed over every projected bill: HB 1, SB 2518 | HB 1C, HB 5403E (FL special sessions end in a
# letter) | HCONRES 135, SJRES 9 (US prefixes run to 7 letters) | HJR A, HJR AA (MI numbers some
# resolutions by letter alone), plus how people type them: H.R. 1, H. R. 1, H.J. Res. 1, HB-1C. A
# prefix is up to 7 letters, each optionally followed by a dot and a space; the letter-only shape needs
# a space or hyphen, so a bare word is never taken for a bill number. OPEN-1787: D.C. writes "B 26-0663",
# "PR 26-0869", "CER 26-0001" (council period, hyphen, number; the only stored identifiers with a hyphen), so one
# optional hyphen and second digit group may follow the first; every other shape is accepted or rejected as before.
_likely_bill_id = re.compile(
    r"(?:[A-Za-z]\.?[ \t]?){1,7}[ \t]*-?[ \t]*\d{1,5}(?:-\d{1,5})?[A-Za-z]{0,2}"
    r"|(?:[A-Za-z]\.?){1,7}[\s-]+[A-Za-z]{1,2}"
)

_BILL_COLUMNS = """
    s.bill_id, s.jurisdiction_id, s.session_identifier, s.identifier, s.title, s.chamber,
    s.latest_action_date, s.latest_action_description
"""

# BROKER-539: the bill's stored stage (computed by openstates-core, columns on opencivicdata_bill), read live when the
# query runs and never copied into ddp_bill_search: a copy would need a projection rebuild after every fill and could
# go stale, like the bill-type label below. The join is on the primary key and sits OUTSIDE the CTE's LIMIT, so it
# touches only the rows that are returned (at most `limit`), never the candidate set. A bill the fill has not reached
# reads NULL in all four.
_STAGE_COLUMNS = "sb.stage, sb.stage_number, sb.stage_group, sb.stopped_in"
_STAGE_JOIN = "LEFT JOIN opencivicdata_bill sb ON sb.id = hits.bill_id"

# Optional exact-session scope, shared by every bill query. People are not session-scoped.
_SESSION_FILTER = (
    "AND (CAST(:session AS varchar) IS NULL OR s.session_identifier = :session)"
)

# OPEN-519: with `bill_types_only`, a bill whose label is not a bill type (a Massachusetts report, order, communication
# or study request) is left out. The label is read from opencivicdata_bill when the query runs, never copied into
# ddp_bill_search: the OPEN-517 relabel does not move updated_at, so a copied label would never be refreshed.
# OPEN-861: nor is an introduced draft's own record (api/bill_types.py), read live the same way.
_BILL_TYPE_FILTER = (
    "AND (NOT CAST(:bill_types_only AS boolean) OR EXISTS ("
    f"SELECT 1 FROM opencivicdata_bill b WHERE b.id = s.bill_id AND {SQL_IS_BILL_TYPE}))"
    " AND (NOT CAST(:exclude_introduced_drafts AS boolean) OR EXISTS ("
    f"SELECT 1 FROM opencivicdata_bill b WHERE b.id = s.bill_id AND {SQL_IS_NOT_INTRODUCED_DRAFT}))"
)

# BROKER-539: with `stage_group`, only bills whose stored stage_group is one of the given values (a bill the fill has
# not reached is NULL and never matches). Read live from opencivicdata_bill like the bill-type label, never copied into
# ddp_bill_search. NULL param = no filter. Applied by the bill legs of /ddp/search only.
_STAGE_GROUP_FILTER = (
    "AND (CAST(:stage_groups AS varchar[]) IS NULL OR EXISTS ("
    "SELECT 1 FROM opencivicdata_bill g WHERE g.id = s.bill_id AND g.stage_group = ANY(:stage_groups)))"
)


def _bill_type_params(
    bill_types_only: bool, exclude_introduced_drafts: bool = False
) -> dict:
    return {
        "bill_types_only": bill_types_only,
        # OPEN-870: `bill_types_only` implies the drafts rule
        "exclude_introduced_drafts": exclude_introduced_drafts or bill_types_only,
        # BROKER-539: no stage filter (suggest shares the fuzzy leg); /ddp/search sets it after this
        "stage_groups": None,
        "bill_types": list(BILL_TYPES),
        "draft_links": list(bill_types.INTRODUCED_DRAFT_LINKS),
    }


# Snippet = first abstract, 240 chars: OpenStates' own public description of the bill. Selected
# only for the rows that survive LIMIT, never for the whole candidate set.
_SNIPPET_LATERAL = """
    LEFT JOIN LATERAL (
        SELECT left(a.abstract, 240) AS snippet
        FROM opencivicdata_billabstract a WHERE a.bill_id = hits.bill_id
        ORDER BY a.id LIMIT 1
    ) ab ON true
"""

EXACT_SQL = text(
    f"""
    WITH hits AS (
        SELECT {_BILL_COLUMNS}, 1.0::float AS score
        FROM ddp_bill_search s
        WHERE s.identifier_norm = upper(regexp_replace(:q, '[\\s.-]', '', 'g'))
          AND s.jurisdiction_id = ANY(:jids) {_SESSION_FILTER} {_BILL_TYPE_FILTER}
          {_STAGE_GROUP_FILTER}
        ORDER BY s.latest_action_date DESC NULLS LAST
        LIMIT :limit
    )
    SELECT hits.*, ab.snippet, {_STAGE_COLUMNS} FROM hits {_SNIPPET_LATERAL} {_STAGE_JOIN}
"""
)

# OPEN-457: a bill whose title, or one of its other titles, contains the whole typed phrase ranks ahead of bills
# that only share some of its words, and among those the one whose SHORTEST such title is shortest comes first
# (the phrase is most of that title: "One Big Beautiful Bill Act" for HR 1, against 115 or more characters for
# the thirteen bills that merely mention it; measured on the dev copy). "Holds the phrase" means the typed words,
# in order, as whole words (`:like`, see `_like`); it is NULL when the query is one word or a bill number ("tax"
# stays ranked by text relevance alone), and a half-typed last word ("daylight sav") holds nothing. NULL here =
# no title holds the phrase. The tie-break after it is the usual one.
_PHRASE_LEN = (
    "(SELECT min(char_length(t)) "
    "FROM unnest(string_to_array(s.title || E'\\n' || s.alt_titles, E'\\n')) AS t "
    "WHERE CAST(:like AS text) IS NOT NULL AND t ~* CAST(:like AS text))"
)


def _fts_sql(phrase: bool):
    """Full-text leg. With a phrase (two or more words) a bill holding it in a title ranks first; without one the
    query is exactly what it was before OPEN-457 (no per-row title scan: a common word has 60,000 candidates)."""
    order = f"{_PHRASE_LEN} NULLS LAST, " if phrase else ""
    return text(
        f"""
    WITH hits AS (
        SELECT {_BILL_COLUMNS}, ts_rank_cd(s.fts, query)::float AS score
        FROM ddp_bill_search s, websearch_to_tsquery('english', :q) query
        WHERE s.fts @@ query AND s.jurisdiction_id = ANY(:jids) {_SESSION_FILTER} {_BILL_TYPE_FILTER}
          {_STAGE_GROUP_FILTER}
        ORDER BY {order}score DESC, s.latest_action_date DESC NULLS LAST
        LIMIT :limit
    )
    SELECT hits.*, ab.snippet, {_STAGE_COLUMNS} FROM hits {_SNIPPET_LATERAL} {_STAGE_JOIN}
"""
    )


# OPEN-457: with a phrase, a bill's OTHER titles are CANDIDATES for the fuzzy tier when they contain the typed phrase
# as whole words (case-insensitive, `:like` is a word-bounded regex the trigram index answers: "daylight sav" typed
# half-way matches no alternate title, so as-you-type and misspelt queries rank exactly as before), and a candidate is
# then scored with word_similarity like a main title, so the two kinds sit on one scale ("school lun" must not score a
# perfect 1.0 against an alternate title and push the bills titled "School Lunch ..." down: seen in the judged set).
# Running word_similarity as the candidate test itself made this leg 2 to 4 times slower on the 75,805-bill dev copy
# ("FEHB Protection Act" 104 ms to 430 ms); the regex test adds 10 to 30 ms. A single word has no phrase and runs the
# query that was here before, unchanged: the full-text leg finds it (`alt_titles` is in `fts` at the title weight).
def _fuzzy_title_sql(phrase: bool):
    if not phrase:
        return text(
            f"""
    WITH hits AS (
        SELECT {_BILL_COLUMNS}, word_similarity(:q, s.title)::float AS score
        FROM ddp_bill_search s
        WHERE :q <% s.title AND s.jurisdiction_id = ANY(:jids) {_SESSION_FILTER} {_BILL_TYPE_FILTER}
          {_STAGE_GROUP_FILTER}
        ORDER BY score DESC, s.latest_action_date DESC NULLS LAST
        LIMIT :limit
    )
    SELECT hits.*, ab.snippet, {_STAGE_COLUMNS} FROM hits {_SNIPPET_LATERAL} {_STAGE_JOIN}
"""
        )
    return text(
        f"""
    WITH hits AS (
        SELECT {_BILL_COLUMNS},
               greatest(word_similarity(:q, s.title),
                        CASE WHEN s.alt_titles ~* :like THEN word_similarity(:q, s.alt_titles) ELSE 0.0 END
               )::float AS score,
               {_PHRASE_LEN} AS phrase_len
        FROM ddp_bill_search s
        WHERE (:q <% s.title OR s.alt_titles ~* :like)
          AND s.jurisdiction_id = ANY(:jids) {_SESSION_FILTER} {_BILL_TYPE_FILTER}
          {_STAGE_GROUP_FILTER}
        ORDER BY score DESC, phrase_len NULLS LAST, s.latest_action_date DESC NULLS LAST
        LIMIT :limit
    )
    SELECT hits.*, ab.snippet, {_STAGE_COLUMNS} FROM hits {_SNIPPET_LATERAL} {_STAGE_JOIN}
"""
    )


FTS_SQL, FTS_PHRASE_SQL = _fts_sql(False), _fts_sql(True)
FUZZY_TITLE_SQL, FUZZY_TITLE_PHRASE_SQL = _fuzzy_title_sql(False), _fuzzy_title_sql(
    True
)

HYDRATE_BILLS_SQL = text(
    f"""
    WITH hits AS (
        SELECT {_BILL_COLUMNS}, 0.0::float AS score
        FROM ddp_bill_search s
        WHERE s.bill_id = ANY(:ids) AND s.jurisdiction_id = ANY(:jids) {_SESSION_FILTER} {_BILL_TYPE_FILTER}
    )
    SELECT hits.*, ab.snippet, {_STAGE_COLUMNS},
           (SELECT b.classification FROM opencivicdata_bill b WHERE b.id = hits.bill_id) AS classification
    FROM hits {_SNIPPET_LATERAL} {_STAGE_JOIN}
"""
)

HYDRATE_PEOPLE_SQL = text(
    """
    SELECT p.id, p.name, p.primary_party, p.current_jurisdiction_id,
           p."current_role" ->> 'title'              AS role_title,
           p."current_role" ->> 'org_classification' AS chamber,
           p."current_role" ->> 'district'           AS district,
           0.0::float AS score
    FROM opencivicdata_person p
    WHERE p.id = ANY(:ids) AND p.current_jurisdiction_id = ANY(:jids)
"""
)

COVERAGE_SQL = text(
    """
    SELECT sess.jurisdiction_id,
           count(*)                                         AS bills,
           count(s.bill_id)                                 AS projected,
           count(*) FILTER (WHERE EXISTS (
               SELECT 1 FROM ddp_bill_version_document d
               WHERE d.bill_id = b.id AND NOT d.is_error AND coalesce(d.raw_text, '') <> ''
           ))                                               AS with_text,
           count(*) FILTER (WHERE EXISTS (
               SELECT 1 FROM opencivicdata_billabstract a WHERE a.bill_id = b.id
           ))                                               AS with_abstract
    FROM opencivicdata_bill b
    JOIN opencivicdata_legislativesession sess ON sess.id = b.legislative_session_id
    LEFT JOIN ddp_bill_search s ON s.bill_id = b.id
    WHERE sess.jurisdiction_id = ANY(:jids)
    GROUP BY sess.jurisdiction_id
    ORDER BY sess.jurisdiction_id
"""
)

PEOPLE_COVERAGE_SQL = text(
    """
    SELECT current_jurisdiction_id, count(*) AS people FROM opencivicdata_person
    WHERE current_jurisdiction_id = ANY(:jids) GROUP BY current_jurisdiction_id
"""
)

SAMPLE_SQL = text(
    """
    SELECT bill_id FROM ddp_bill_search WHERE jurisdiction_id = ANY(:jids)
    ORDER BY random() LIMIT :n
"""
)

# Type-ahead order for a typed bill number (OPEN-316): shorter numbers first, so the bills numbered exactly
# what was typed come before longer ones ("HB 1" before HB 10 before HB 116: every match starts with the
# typed text, so the exact number is always the shortest), newest action first within a length, and
# last-resort keys so the order never depends on how Postgres happens to scan. It is applied inside the
# CTE (to pick the rows that survive LIMIT) and again on the way out, because the order of a CTE's rows is
# not part of its contract.
PREFIX_SQL = text(
    f"""
    WITH hits AS (
        SELECT {_BILL_COLUMNS}, 1.0::float AS score, s.identifier_norm,
               length(s.identifier_norm) AS norm_len
        FROM ddp_bill_search s
        WHERE s.identifier_norm LIKE upper(regexp_replace(:q, '[\\s.-]', '', 'g')) || '%'
          AND s.jurisdiction_id = ANY(:jids) {_SESSION_FILTER} {_BILL_TYPE_FILTER}
        ORDER BY norm_len, s.latest_action_date DESC NULLS LAST,
                 s.identifier_norm, s.jurisdiction_id, s.bill_id
        LIMIT :limit
    )
    SELECT hits.*, NULL::text AS snippet, {_STAGE_COLUMNS} FROM hits {_STAGE_JOIN}
    ORDER BY hits.norm_len, hits.latest_action_date DESC NULLS LAST,
             hits.identifier_norm, hits.jurisdiction_id, hits.bill_id
"""
)

# People need no projection: 4.6k people and 7.7k aliases scan in ~20 ms. Alias-aware: the best
# score over the person's own name and every opencivicdata_personname row.
PEOPLE_SQL = text(
    """
    WITH names AS (
        SELECT p.id AS person_id, p.name AS matched_name FROM opencivicdata_person p
        UNION ALL
        SELECT n.person_id, n.name FROM opencivicdata_personname n
    )
    SELECT p.id, p.name, p.primary_party, p.current_jurisdiction_id,
           p."current_role" ->> 'title'              AS role_title,
           p."current_role" ->> 'org_classification' AS chamber,
           p."current_role" ->> 'district'           AS district,
           max(word_similarity(:q, names.matched_name))::float AS score
    FROM names JOIN opencivicdata_person p ON p.id = names.person_id
    WHERE :q <% names.matched_name AND p.current_jurisdiction_id = ANY(:jids)
    GROUP BY p.id, p.name, p.primary_party, p.current_jurisdiction_id, p."current_role"
    ORDER BY score DESC, p.name
    LIMIT :limit
"""
)

# OPEN-326: the score a transposition hit carries. A hit is a real surname that is the typed word with two adjacent
# letters swapped, so it is one edit from an exact match, but it was scored at the 0.5 threshold, the least a hit can
# score, and "Garica" then lost to bills whose titles merely share trigrams with it (0.57; measured 2026-10-06 on 245
# one-swap typos of real current surnames: the best bill title scored a median 0.57, p95 0.75), so the suggest cut
# of 8 showed bills and no Garcia. 0.9 is above those weak title matches and below 1.0, which is the typed word
# itself being a word of a title or a name, still the stronger evidence.
TRANSPOSED_SURNAME_SCORE = 0.9

# OPEN-326: a swapped pair of letters destroys most of a short surname's trigrams, so "Smtih" scores 0.33 against
# "Adam Smith" and falls under the 0.5 threshold above (measured 2026-10-05 on the 4,651 current legislators:
# a lowered threshold finds it only at 0.3, where ordinary words such as "budget" and "housing" start returning
# legislators, 5 of 33 non-name queries at 0.5 against 27 of 33 at 0.3). So the transposed spellings of a one-word
# query are also matched EXACTLY against surnames: every hit is a real surname that is the typed word with two
# adjacent letters swapped, which no loose similarity can produce (an ordinary word that happens to be one swap
# away from a surname would still match; none of 33 sampled non-name queries did). Aliases count, as in
# PEOPLE_SQL. The comparison is on lower() in the database, so a non-ASCII surname needs a UTF-8 database.
PEOPLE_TRANSPOSED_SQL = text(
    r"""
    WITH names AS (
        SELECT p.id AS person_id, p.name AS matched_name FROM opencivicdata_person p
        UNION ALL
        SELECT n.person_id, n.name FROM opencivicdata_personname n
    )
    SELECT p.id, p.name, p.primary_party, p.current_jurisdiction_id,
           p."current_role" ->> 'title'              AS role_title,
           p."current_role" ->> 'org_classification' AS chamber,
           p."current_role" ->> 'district'           AS district,
           CAST(:score AS float)                     AS score
    FROM names JOIN opencivicdata_person p ON p.id = names.person_id
    WHERE p.current_jurisdiction_id = ANY(:jids)
      AND lower(names.matched_name) ~ :pattern
    GROUP BY p.id, p.name, p.primary_party, p.current_jurisdiction_id, p."current_role"
    ORDER BY p.name
    LIMIT :limit
"""
)


def _surname_pattern(variants: List[str]) -> str:
    """One regular expression for "the last word of the name, before an optional generational suffix, is one of
    `variants`". The variants are letters only (`_ONE_WORD` guarantees it), so they need no escaping. One pattern
    per row is a third faster than stripping the suffix and then cutting the last word (measured 2026-10-06 on the
    4,090 people and 7,016 aliases of the Mac's database: 11.8 ms to 7.9 ms, the same rows for every query tried)."""
    return r"(^|\s)(" + "|".join(variants) + r")(,?\s+(jr|sr|ii|iii|iv|md)\.?)?\s*$"


_ONE_WORD = re.compile(
    r"[^\W\d_]{4,30}"
)  # letters only (accents allowed): one word, 4 to 30 letters


def _transposed_spellings(q: str) -> List[str]:
    """The lower-cased query with each pair of adjacent DIFFERENT letters swapped, one spelling per swap; empty
    unless the query is a single alphabetic word of 4 to 30 letters (a phrase, a number or a hyphenated name
    is left to the trigram match alone)."""
    word = q.strip().lower()
    if not _ONE_WORD.fullmatch(word):
        return []
    return sorted(
        {
            word[:i] + word[i + 1] + word[i] + word[i + 2 :]
            for i in range(len(word) - 1)
            if word[i] != word[i + 1]
        }
    )


def _abbr(jurisdiction_id: str) -> str:
    return lookup(jurisdiction_id=jurisdiction_id).abbr.upper()


def _jurisdiction_name(jurisdiction_id: str) -> str:
    return lookup(jurisdiction_id=jurisdiction_id).name


def _jurisdiction_ids(codes: List[str]) -> List[str]:
    if not codes:
        raise HTTPException(400, "at least one 'jurisdiction' is required")
    ids = []
    for code in codes:
        try:
            ids.append(lookup(abbr=code.lower()).jurisdiction_id)
        except KeyError:
            raise HTTPException(400, f"unknown jurisdiction '{code}'")
    return ids


def _bill_hit(row) -> dict:
    return {
        "entity_type": "bill",
        "id": row.bill_id,
        "identifier": row.identifier,
        "title": row.title,
        "jurisdiction": _abbr(row.jurisdiction_id),
        "jurisdiction_name": _jurisdiction_name(row.jurisdiction_id),
        "session": row.session_identifier,
        "chamber": row.chamber,
        "latest_action_date": row.latest_action_date,
        "latest_action_description": row.latest_action_description,
        "snippet": row.snippet,
        "stage": row.stage,
        "stage_number": row.stage_number,
        "stage_group": row.stage_group,
        "stopped_in": row.stopped_in,
        "score": row.score,
    }


def _person_hit(row) -> dict:
    return {
        "entity_type": "person",
        "id": row.id,
        "name": row.name,
        "party": row.primary_party,
        "jurisdiction": _abbr(row.current_jurisdiction_id),
        "jurisdiction_name": _jurisdiction_name(row.current_jurisdiction_id),
        "role_title": row.role_title,
        "chamber": row.chamber,
        "district": row.district,
        "score": row.score,
    }


def _people_hits(db: Session, params: dict) -> List[dict]:
    """People for the query: the trigram matches, then (OPEN-326) anyone whose surname is the typed word with two
    adjacent letters swapped. A transposition hit is scored `TRANSPOSED_SURNAME_SCORE`, above the weak title
    matches a misspelled word collects and below an exact word match. A person found both ways appears once, with
    the higher of the two scores, so everyone with the corrected surname ranks together. Each query is limited
    separately, so this can return up to twice `limit`: the callers sort the merged list and cut it to `limit`."""
    hits = [_person_hit(r) for r in db.execute(PEOPLE_SQL, params)]
    variants = _transposed_spellings(params["q"])
    if variants:
        found = {h["id"]: h for h in hits}
        rows = db.execute(
            PEOPLE_TRANSPOSED_SQL,
            {
                **params,
                "pattern": _surname_pattern(variants),
                "score": TRANSPOSED_SURNAME_SCORE,
            },
        )
        for r in rows:
            if r.id in found:
                found[r.id]["score"] = max(
                    found[r.id]["score"], TRANSPOSED_SURNAME_SCORE
                )
            else:
                hits.append(_person_hit(r))
    return hits


def _rank(hit: dict):
    # Highest score first; on a tie a person outranks a bill (a short typed prefix like "smi" is
    # far more often a name than a title), then a bill whose title holds the whole typed phrase, the shortest
    # such title first (OPEN-457; `_phrase_len` is set on fuzzy bill hits only and removed before the answer
    # leaves). Deterministic so the judged set can pin behaviour.
    phrase_len = hit.get("_phrase_len")
    return (
        -hit["score"],
        0 if hit["entity_type"] == "person" else 1,
        (phrase_len is None, phrase_len or 0),
        hit.get("name") or hit["title"],
    )


def _fuzzy_bill_hit(row) -> dict:
    hit = _bill_hit(row)
    hit["_phrase_len"] = getattr(row, "phrase_len", None)
    return hit


def _validated_types(types: List[str]) -> set:
    wanted = set(types)
    if not wanted or not wanted <= {"bill", "person"}:
        raise HTTPException(400, "types must be any of: bill, person")
    return wanted


def _validated_query(q: str, min_len: int, max_len: int) -> str:
    q = q.strip()
    if not (min_len <= len(q) <= max_len):
        raise HTTPException(400, f"q must be {min_len}-{max_len} characters")
    return q


# The bill-type prefixes that exist in the data (surveyed over every projected bill, 2026-10-05): HB SB HR SR
# S H, HRES SRES HJRES SJRES HCONRES SCONRES, HJR SJR HCR SCR HJ SJ HM SM HJM SJM HCM SCM, SD HD (MA),
# SPB (FL). Longest first so "HCONRES" is not read as "H" + "CONRES". A prefix that is not here is NOT
# treated as a bill number, which fails safe: such a query simply keeps its title matching. Only the
# multi-letter designators may end in letters (FL special sessions: HB 1C): the single-letter H and S take
# digits only (none of the 19,943 real H/S numbers has a letter suffix), so "H2O" is a topic, not bill H 2.
_BILL_DESIGNATORS = (
    "HCONRES",
    "SCONRES",
    "HJRES",
    "SJRES",
    "HRES",
    "SRES",
    "HJR",
    "SJR",
    "HCR",
    "SCR",
    "HJM",
    "SJM",
    "HCM",
    "SCM",
    "SPB",
    "HB",
    "SB",
    "HR",
    "SR",
    "HM",
    "SM",
    "HJ",
    "SJ",
    "HD",
    "SD",
)
_bill_number_like = re.compile(
    r"(?:(?:%s)\d+[A-Z]{0,2}|[HS]\d+)" % "|".join(_BILL_DESIGNATORS)
)


def _is_missing_bill_number(q: str, found_by_number: list) -> bool:
    """True for a query that is a bill number (a recognised designator then digits, however it is spaced or
    dotted: "HB 99999999", "H.J. Res. 1") whose number lookup found nothing. Such a query must find nothing,
    not bills whose TITLES merely share trigrams with it (OPEN-316: "HB 99999999" returned three unrelated
    bills at 0.5 to 0.57 word_similarity). A number that exists keeps its title matches, and anything that
    is not a bill number keeps fuzzy title matching: "school lu" (type-ahead needs it) and numbered topics
    such as "Title 42", "Section 230" or "COVID 19", which are searches for a title, not a bill."""
    if found_by_number:
        return False
    return bool(_bill_number_like.fullmatch(re.sub(r"[\s.-]", "", q).upper()))


def _phrase(q: str) -> Optional[str]:
    """The query as a phrase for the whole-phrase title rank (OPEN-457): lower-cased with its spaces collapsed,
    or None for a single word or a bill number."""
    words = q.lower().split()
    if len(words) < 2 or (
        _likely_bill_id.fullmatch(q) and any(ch.isdigit() for ch in q)
    ):
        return None  # a bill number ("H.R. 1") is the exact tier's, not a phrase ("tax on" is a phrase)
    return " ".join(words)


def _like(q: str) -> Optional[str]:
    """`_phrase` as a word-bounded, case-insensitive regex for a bill's other titles (OPEN-457): the typed words in
    order, separated by spaces or tabs only (never the newline that separates one title from the next in
    `alt_titles`: a phrase must sit inside ONE title), each regex character in them literal. None for a single
    word or a bill number (the query without an alternate-title branch is used)."""
    phrase = _phrase(q)
    if phrase is None:
        return None
    words = [re.sub(r"([.^$*+?()\[\]{}|\\])", r"\\\1", w) for w in phrase.split()]
    return r"\m" + r"[ \t]+".join(words) + r"\M"


def _fuzzy_title(params: dict):
    return FUZZY_TITLE_PHRASE_SQL if params["like"] else FUZZY_TITLE_SQL


def _use_similarity_threshold(db: Session) -> None:
    # is_local=true: applies to this transaction only, never leaks to the pooled connection.
    db.execute(
        text("SELECT set_config('pg_trgm.word_similarity_threshold', :t, true)"),
        {"t": WORD_SIMILARITY_THRESHOLD},
    )


@router.get("")
def search(
    q: str = Query(..., description="Search text."),
    jurisdiction: List[str] = Query(
        [], description="Two-letter codes; at least one required."
    ),
    session: Optional[str] = Query(
        None, description="Exact session identifier; bills only."
    ),
    types: List[str] = Query(["bill", "person"], description="Any of: bill, person."),
    limit: int = Query(20, ge=1, le=MAX_LIMIT),
    bill_types_only: bool = Query(
        False,
        description="OPEN-519: bills only of a bill type (api/bill_types.py); off by default.",
    ),
    exclude_introduced_drafts: bool = Query(
        False, description=EXCLUDE_INTRODUCED_DRAFTS_HELP
    ),
    stage_group: List[StageGroup] = Query(
        [],
        description=(
            "BROKER-539: bills only whose stored stage_group is any of the given values (repeat the parameter); "
            "a bill with no stage yet never matches; people are unaffected; an unknown value is a 422."
        ),
    ),
    db: Session = Depends(get_db),
    auth: str = Depends(apikey_auth),
):
    """Three ranked lists, deliberately NOT fused here (scales differ; the broker fuses them):
    `exact` (bill-number match), `text` (full-text rank over title/abstract/current text) and
    `names` (bill titles and legislator names on one shared word_similarity scale, so the two
    kinds are directly comparable and pre-merged)."""
    started = time.monotonic()
    q = _validated_query(q, 1, MAX_QUERY_CHARS)
    jids = _jurisdiction_ids(jurisdiction)
    wanted = _validated_types(types)
    params = {
        "q": q,
        "jids": jids,
        "limit": limit,
        "session": session,
        "like": _like(q),
        **_bill_type_params(bill_types_only, exclude_introduced_drafts),
        "stage_groups": [g.value for g in stage_group] or None,
    }
    _use_similarity_threshold(db)

    exact, text_hits, names = [], [], []
    if "bill" in wanted:
        if _likely_bill_id.fullmatch(q):
            exact = [_bill_hit(r) for r in db.execute(EXACT_SQL, params)]
        text_hits = [
            _bill_hit(r)
            for r in db.execute(FTS_PHRASE_SQL if params["like"] else FTS_SQL, params)
        ]
    if len(q) >= 3:  # trigram matching is meaningless below three characters
        if "bill" in wanted and not _is_missing_bill_number(q, exact):
            names += [
                _fuzzy_bill_hit(r) for r in db.execute(_fuzzy_title(params), params)
            ]
        if "person" in wanted:
            names += _people_hits(db, params)
        names.sort(key=_rank)
        for hit in names:
            hit.pop("_phrase_len", None)
    return {
        "q": q,
        "exact": exact,
        "text": text_hits,
        "names": names[:limit],
        "elapsed_ms": round((time.monotonic() - started) * 1000, 1),
    }


@router.get("/suggest")
def suggest(
    q: str = Query(...),
    jurisdiction: List[str] = Query([]),
    limit: int = Query(8, ge=1, le=10),
    bill_types_only: bool = Query(
        False,
        description="OPEN-519: bills only of a bill type (api/bill_types.py); off by default.",
    ),
    exclude_introduced_drafts: bool = Query(
        False, description=EXCLUDE_INTRODUCED_DRAFTS_HELP
    ),
    db: Session = Depends(get_db),
    auth: str = Depends(apikey_auth),
):
    """Type-ahead: bill-number prefixes first, then title and name matches on the shared
    word_similarity scale. No full-text branch (too slow and too loose for as-you-type)."""
    started = time.monotonic()
    q = _validated_query(q, 2, 100)
    jids = _jurisdiction_ids(jurisdiction)
    params = {
        "q": q,
        "jids": jids,
        "limit": limit,
        "session": None,
        "like": _like(q),
        **_bill_type_params(bill_types_only, exclude_introduced_drafts),
    }
    _use_similarity_threshold(db)

    results: List[dict] = []
    if _likely_bill_id.fullmatch(q):
        results += [_bill_hit(r) for r in db.execute(PREFIX_SQL, params)]
    if len(q) >= 3:
        fuzzy = []
        if not _is_missing_bill_number(q, results):
            fuzzy += [
                _fuzzy_bill_hit(r) for r in db.execute(_fuzzy_title(params), params)
            ]
        fuzzy += _people_hits(db, params)
        fuzzy.sort(key=_rank)
        for hit in fuzzy:
            hit.pop("_phrase_len", None)
        seen = {h["id"] for h in results}
        results += [h for h in fuzzy if h["id"] not in seen]
    return {
        "q": q,
        "results": results[:limit],
        "elapsed_ms": round((time.monotonic() - started) * 1000, 1),
    }


@router.get("/hydrate")
def hydrate(
    ids: List[str] = Query(..., alias="id", max_items=MAX_HYDRATE_IDS),
    jurisdiction: List[str] = Query([]),
    session: Optional[str] = Query(
        None, description="Exact session identifier; bills only."
    ),
    bill_types_only: bool = Query(
        False,
        description="OPEN-519: bills only of a bill type (api/bill_types.py); off by default.",
    ),
    exclude_introduced_drafts: bool = Query(
        False, description=EXCLUDE_INTRODUCED_DRAFTS_HELP
    ),
    db: Session = Depends(get_db),
    auth: str = Depends(apikey_auth),
):
    """Details for ids another source found (a Pinecone hit, a broker row): 'ocd-bill/...' and
    'ocd-person/...' ids, mixed freely. Doubles as the scope check -- an id outside the requested
    jurisdictions (or session), or not in the projection, is simply absent from the response."""
    jids = _jurisdiction_ids(jurisdiction)
    bill_ids = [i for i in ids if i.startswith("ocd-bill/")]
    person_ids = [i for i in ids if i.startswith("ocd-person/")]
    hits = []
    if bill_ids:
        params = {
            "ids": bill_ids,
            "jids": jids,
            "session": session,
            **_bill_type_params(bill_types_only, exclude_introduced_drafts),
        }
        # OPEN-519: each bill's label, so a caller can see what an item is
        hits += [
            dict(_bill_hit(r), classification=list(r.classification or []))
            for r in db.execute(HYDRATE_BILLS_SQL, params)
        ]
    if person_ids:
        hits += [
            _person_hit(r)
            for r in db.execute(HYDRATE_PEOPLE_SQL, {"ids": person_ids, "jids": jids})
        ]
    return {"results": hits}


@router.get("/coverage")
def coverage(
    jurisdiction: List[str] = Query([]),
    sample: int = Query(
        0, ge=0, le=1000, description="Also return this many random bill ids."
    ),
    db: Session = Depends(get_db),
    auth: str = Depends(apikey_auth),
):
    """Per-jurisdiction completeness for the Phase 0 report (PLAN §4.4, §4.5.7): bills, projected rows,
    bills with usable archived text, bills with an abstract, people. On an instance that does not
    replicate abstracts and people (the Mac subscriber, §4.5.6) the last three read as zero/low."""
    jids = _jurisdiction_ids(jurisdiction)
    rows = db.execute(COVERAGE_SQL, {"jids": jids}).fetchall()
    people = {
        r.current_jurisdiction_id: r.people
        for r in db.execute(PEOPLE_COVERAGE_SQL, {"jids": jids})
    }
    out = {
        "jurisdictions": [
            {
                "jurisdiction": _abbr(r.jurisdiction_id),
                "bills": r.bills,
                "projected": r.projected,
                "with_text": r.with_text,
                "with_abstract": r.with_abstract,
                "people": people.get(r.jurisdiction_id, 0),
            }
            for r in rows
        ]
    }
    if sample:
        out["sample_ids"] = [
            r.bill_id for r in db.execute(SAMPLE_SQL, {"jids": jids, "n": sample})
        ]
    return out


@router.post("/refresh")
def refresh(
    jurisdiction: Optional[str] = Query(
        None, description="Two-letter code; omit for all."
    ),
    limit: int = Query(200, ge=1, le=1000),
    auth: str = Depends(apikey_auth),
):
    """Bring ddp_bill_search up to date. Bounded per call; a caller loops while `more` is true."""
    jid = _jurisdiction_ids([jurisdiction])[0] if jurisdiction else None
    with engine.connect() as conn:
        # The all-jurisdictions form of refresh_batch reads ddp_bill_search before anything has ensured
        # it exists, so on a fresh instance the first POST must create it (OPEN-308 review carry-over).
        # Idempotent, so it is also safe to repeat on every call.
        search_projection.ensure_schema(conn)
        return search_projection.refresh_batch(conn, jurisdiction_id=jid, limit=limit)
