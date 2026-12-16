"""DDP jurisdiction enrollment (OPEN-318 slice 4 / OPEN-329). Mounted at /ddp/enrollment; ddp-api's
/openstates/* catch-all proxy forwards it with no ddp-api change.

GET /ddp/enrollment returns, per jurisdiction, which features it is enrolled in, read from ddp-open-states'
`jurisdictions.yaml` (the single source of truth for that). The file is mounted read-only into the container
(ddp-open-states `deploy/docker-compose.*.yml`); the path comes from DDP_JURISDICTIONS_MANIFEST (default
/app/jurisdictions.yaml). It exists so separate deployables (ddp-broker-py first) can read the list at run time
instead of each keeping a hand-edited copy. Read-only, and a trimmed view: no scrape timeouts, WAF or onboarding
detail. The file is re-read when its mtime changes, so a `git pull` of the checkout is picked up without a restart.

No `tier` (OPEN-520): the manifest is dropping it (OPEN-521, ddp-sync decides timing), and no reader of this route used
it (the broker reads `status`). The loader reads only name, status, archive.enabled and the
enrollment block, so a manifest with or without `tier` (or `archive.scheduled`) is served the same.

If the file is missing or not in the expected shape the answer is 503 with the reason, never an empty list: a
caller that cannot get the list must say so, not quietly serve "nothing is enrolled".

No `actions` (OPEN-544): the manifest's `actions.newest_first` (BROKER-368) is gone, since every state's bill actions
are stored oldest first, and the broker no longer reads it. A stray `actions` block in a manifest (an older copy on a
host) is ignored whatever it holds: never served, never a 503.

Nothing Voatz is served (BROKER-494; Ramon, 2026-11-13: "api-v3 should only be serving up the ddp-open-states
data. it's the responsibility of the broker to bring together data from openstates, voatz, legbot, etc."). A state's
Voatz test precinct and its private poll creator id (BROKER-482) live in its Voatz entry in AWS Secrets Manager, read
by the broker. A stray `voatz` block in a manifest (an older copy on a host) is ignored whatever it holds: never
served, never a 503.

Chamber names (OPEN-556, PLAN-state-specific-handling C7): each entry's `chambers` block (the legislature's own names
for its upper and lower chambers, and `unicameral` for a one-house legislature, Nebraska, whose one name is in `upper`
and whose `lower` is null) is served as it is, so the website and ddp-sync stop printing "House"/"Senate" everywhere.
The manifest's validator requires the block on every entry, so a manifest without it (or with a misshapen one) is not
in the expected shape: 503. Release order: the manifest first on each host, then this; a rollback goes the other way
(this first, then the manifest).

Layers and seat names (OPEN-1641, PLAN-municipal-pilot-dc.md section 5 Option B, section 8 Phase 1(c)): an entry's
optional `layers` list (ddp-open-states OPEN-1640: the map layers a jurisdiction has, which ids the map draws, how
a seat is named; D.C.'s council wards first) is served as `layers`, in the manifest's own order and field names. Only a
jurisdiction whose entry has the block gets the key: for every other jurisdiction the JSON is exactly what it was (no
`layers: null`). A block that is not a list of the expected shape is a 503, as for `chambers`. `id_pattern` is a Python
regular expression (the seat number is the named group `(?P<n>...)`); a JavaScript reader writes it `(?<n>...)`. The
rules between the fields are the manifest validator's. Release order: either; a manifest with `layers` read by an older
api-v3 is served without it (the loader reads only what it names), and a newer api-v3 reading a manifest without it
serves what it always did.

Time zone (OPEN-1688, NEXT-403 route B): every entry whose abbreviation openstates-core has metadata for carries
`timezone`, core's own `capital_tz` (the capital's IANA zone, which is the legislature's zone; a two-zone state gets
the capital's). The manifest holds no time zone and the validator is unchanged. The manifest key is the lower-case
code; core's `lookup(abbr=...)` takes it as it is, so the keyword-named `or` and `in` need no special case, and `us`
is US Congress. A place core has no metadata for (an old manifest, an unknown key) is served exactly as before,
without the key, never a 503. Release order: this first, then the broker's serializer.
"""
import datetime
import os
import threading
from typing import Dict, List, Optional

import yaml
from fastapi import APIRouter, Depends, HTTPException
from openstates.metadata import lookup
from pydantic import BaseModel, Field

from .auth import apikey_auth

router = APIRouter(prefix="/ddp/enrollment", tags=["ddp-enrollment"])

MANIFEST_ENV = "DDP_JURISDICTIONS_MANIFEST"
DEFAULT_MANIFEST_PATH = "/app/jurisdictions.yaml"

_lock = threading.Lock()
_cache = {}  # path -> (mtime, parsed jurisdictions dict)


class Chambers(BaseModel):
    unicameral: bool = Field(
        ..., description="true for a one-house legislature (Nebraska)"
    )
    upper: str = Field(
        ...,
        example="Senate",
        description="The upper chamber's name; a one-house legislature's one name",
    )
    lower: Optional[str] = Field(
        ...,
        example="House of Delegates",
        description="The lower chamber's name; null for a one-house legislature",
    )


class SharedSeat(BaseModel):
    id: str = Field(
        ...,
        example="DC0000C",
        description="The seat every voter shares; the map does not draw it",
    )
    label: str = Field(..., example="At-large")


class Layer(BaseModel):
    id: str = Field(
        ...,
        example="council",
        description="The layer's name (the broker's layer vocabulary; also its outline file stem)",
    )
    label: str = Field(
        ..., example="Council wards", description="The layer toggle's text"
    )
    id_pattern: str = Field(
        ...,
        example="^DC000(?P<n>[1-8])C$",
        description="Regular expression every district id of the layer matches; group n is the seat number",
    )
    drawn: List[str] = Field(
        ..., description="The district ids the map draws (each matches id_pattern)"
    )
    seat_label: str = Field(
        ..., example="Ward {n}", description="A seat's name; {n} is the seat number"
    )
    shared_seat: Optional[SharedSeat] = Field(
        None, description="A seat every voter shares that is not drawn; absent if none"
    )


class JurisdictionEnrollment(BaseModel):
    name: str = Field(..., example="North Carolina")
    status: str = Field(
        ...,
        example="probing",
        description="probing | scraping | validating | archived | live | paused",
    )
    archive: bool = Field(..., description="archive.enabled in the manifest")
    enrollment: Dict[str, bool] = Field(
        ...,
        description=(
            "Every boolean under the manifest's `enrollment:` block, e.g. people_refresh, search_refresh, "
            "embedding, cloud_path, api_smoke_test, qa_sweep, legbot_replica."
        ),
    )
    chambers: Chambers = Field(
        ..., description="The legislature's own chamber names (manifest `chambers:`)"
    )
    layers: Optional[List[Layer]] = Field(
        None,
        description="The map layers and seat names (manifest `layers:`); the key is absent when the entry has none",
    )
    timezone: Optional[str] = Field(
        None,
        example="America/New_York",
        description=(
            "The legislature's IANA time zone: openstates-core's `capital_tz` for this place (not from the manifest); "
            "the key is absent when core has no metadata for the place"
        ),
    )


class EnrollmentResponse(BaseModel):
    manifest_mtime: datetime.datetime = Field(
        ...,
        description="When the mounted manifest file was last changed: a stale checkout shows here.",
    )
    jurisdictions: Dict[str, JurisdictionEnrollment]


def _unavailable(reason: str):
    return HTTPException(503, detail=f"jurisdiction manifest unavailable: {reason}")


def _chambers(block):
    """The manifest's `chambers` block (OPEN-556). Only the shape is checked here, as for `enrollment`; the rules
    between the fields (a one-house legislature has no lower chamber) are the manifest validator's."""
    unicameral, upper, lower = block["unicameral"], block["upper"], block["lower"]
    if not isinstance(unicameral, bool):
        raise TypeError("chambers.unicameral is not a boolean")
    if not isinstance(upper, str) or not (lower is None or isinstance(lower, str)):
        raise TypeError("chamber names must be text (lower may be null)")
    return {"unicameral": unicameral, "upper": upper, "lower": lower}


def _layers(block):
    """The manifest's `layers` list (OPEN-1641). Only the shape is checked here, as for `chambers`; the rules between
    the fields (ids match the pattern, the shared seat is not drawn) are the manifest validator's."""
    if not isinstance(block, list):
        raise TypeError("layers is not a list")
    layers = []
    for layer in block:
        if not isinstance(layer, dict):
            raise TypeError("a layer is not a mapping")
        out = {}
        for key in ("id", "label", "id_pattern", "seat_label"):
            if not isinstance(layer[key], str):
                raise TypeError(f"layer {key} must be text")
            out[key] = layer[key]
        drawn = layer["drawn"]
        if not isinstance(drawn, list) or not all(isinstance(d, str) for d in drawn):
            raise TypeError("layer drawn must be a list of ids")
        out["drawn"] = list(drawn)
        shared = layer.get("shared_seat")
        if shared is not None:
            if not (
                isinstance(shared, dict)
                and isinstance(shared["id"], str)
                and isinstance(shared["label"], str)
            ):
                raise TypeError("layer shared_seat must be {id, label} text")
            out["shared_seat"] = {"id": shared["id"], "label": shared["label"]}
        layers.append(out)
    return layers


def _capital_tz(code):
    """openstates-core's `capital_tz` for a manifest key (OPEN-1688), or None when core has no metadata for it."""
    try:
        return lookup(abbr=str(code)).capital_tz
    except (KeyError, ValueError):
        return None


def _load(path: str):
    try:
        mtime = os.stat(path).st_mtime
    except OSError as exc:
        raise _unavailable(f"cannot read {path} ({exc.strerror or exc})")
    with _lock:
        cached = _cache.get(path)
    if cached and cached[0] == mtime:
        return mtime, cached[1]
    try:
        with open(path) as f:
            raw = yaml.safe_load(f)
    except (OSError, yaml.YAMLError) as exc:
        raise _unavailable(f"{path} is not readable YAML ({exc})")
    if not isinstance(raw, dict) or not raw:
        raise _unavailable(f"{path} has no jurisdictions")
    parsed = {}
    for code, entry in raw.items():
        try:
            # `embedding_sessions` (SYNC-267) is the one non-boolean key the manifest validator allows under
            # `enrollment`: null or a list of session ids, read only by ddp-sync. It is checked here and not served,
            # so `enrollment` stays booleans only for every consumer.
            enrollment = dict(entry["enrollment"])
            sessions = enrollment.pop("embedding_sessions", None)
            if not (
                sessions is None
                or (
                    isinstance(sessions, list)
                    and all(isinstance(s, str) for s in sessions)
                )
            ):
                raise TypeError("embedding_sessions must be null or a list of text")
            if not all(isinstance(v, bool) for v in enrollment.values()):
                raise TypeError("non-boolean enrollment value")
            row = {
                "name": entry["name"],
                "status": entry["status"],
                "archive": bool(entry["archive"]["enabled"]),
                "enrollment": enrollment,
                "chambers": _chambers(entry["chambers"]),
            }
            if entry.get("layers") is not None:
                row["layers"] = _layers(entry["layers"])
            timezone = _capital_tz(code)
            if timezone is not None:
                row["timezone"] = timezone
            # Neither an `actions` block (OPEN-544) nor a `voatz` block (BROKER-494)
            # is read.
            parsed[str(code).lower()] = row
        # pydantic's ValidationError is a ValueError
        except (KeyError, TypeError, ValueError) as exc:
            raise _unavailable(
                f"{path}: entry '{code}' is not in the expected shape ({exc})"
            )
    with _lock:
        _cache[path] = (mtime, parsed)
    return mtime, parsed


@router.get(
    "",
    response_model=EnrollmentResponse,
    # a jurisdiction without `layers` (or `timezone`) has no such key (not `null`); `lower: null` in chambers is set,
    # so it stays
    response_model_exclude_unset=True,
    summary="Which jurisdictions are enrolled in which feature",
)
def get_enrollment(auth: str = Depends(apikey_auth)):
    mtime, jurisdictions = _load(os.environ.get(MANIFEST_ENV, DEFAULT_MANIFEST_PATH))
    return {
        "manifest_mtime": datetime.datetime.fromtimestamp(
            mtime, tz=datetime.timezone.utc
        ),
        "jurisdictions": jurisdictions,
    }
