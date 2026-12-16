"""OPEN-329: GET /ddp/enrollment serves the mounted jurisdictions.yaml. The route reads a file, so these tests
only need a temp manifest (the session fixtures in conftest still create the test database)."""
import os
import time

import pytest
import yaml

from openstates.metadata import STATES_BY_ABBR, lookup

from api import ddp_enrollment

URL = "/ddp/enrollment"
TWO_HOUSES = {
    "unicameral": False,
    "upper": "Senate",
    "lower": "House of Representatives",
}


def _core_tz(code):
    """What openstates-core itself says (OPEN-1688): the expected value is read from core, never copied here."""
    return lookup(abbr=code).capital_tz


def _entry(status="live", tier="secondary", archive=True, scheduled=None, **enrollment):
    """One manifest entry. tier=None leaves `tier` out (the shape after OPEN-521); `scheduled` is set only if given."""
    base = {"people_refresh": True, "search_refresh": False, "legbot_replica": True}
    base.update(enrollment)
    entry = {
        "name": "Somewhere",
        "status": status,
        "scrape": {"timeout_s": 21600},  # not served
        "archive": {"enabled": archive, "timeout_s": 14400},
        "enrollment": base,
        "waf": {"profile": "none"},
        "chambers": dict(TWO_HOUSES),
    }
    if tier is not None:
        entry["tier"] = tier
    if scheduled is not None:
        entry["archive"]["scheduled"] = scheduled
    return entry


@pytest.fixture
def manifest(tmp_path, monkeypatch):
    path = tmp_path / "jurisdictions.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "nc": _entry("probing"),
                "US": _entry(tier="primary", legbot_replica=False),
            }
        )
    )
    monkeypatch.setenv(ddp_enrollment.MANIFEST_ENV, str(path))
    ddp_enrollment._cache.clear()
    return path


def test_serves_every_jurisdiction_with_its_features(client, manifest):
    body = client.get(URL).json()
    assert set(body["jurisdictions"]) == {"nc", "us"}  # codes are lower-cased
    nc = body["jurisdictions"]["nc"]
    assert nc == {
        "name": "Somewhere",
        "status": "probing",
        "archive": True,
        "enrollment": {
            "people_refresh": True,
            "search_refresh": False,
            "legbot_replica": True,
        },
        "chambers": TWO_HOUSES,
        "timezone": _core_tz("nc"),
    }
    assert body["jurisdictions"]["us"]["enrollment"]["legbot_replica"] is False
    assert body["manifest_mtime"].endswith("Z") or "+00:00" in body["manifest_mtime"]


def test_does_not_serve_internal_detail(client, manifest):
    text = client.get(URL).text
    for private in ("timeout_s", "waf", "onboarding", "scrape", "tier"):
        assert private not in text


def _serve(client, tmp_path, monkeypatch, manifest_dict):
    path = tmp_path / "jurisdictions.yaml"
    path.write_text(yaml.safe_dump(manifest_dict))
    monkeypatch.setenv(ddp_enrollment.MANIFEST_ENV, str(path))
    ddp_enrollment._cache.clear()
    response = client.get(URL)
    assert response.status_code == 200, response.text
    return response.json()["jurisdictions"]


EXPECTED_PA = {
    "name": "Somewhere",
    "status": "live",
    "archive": True,
    "enrollment": {
        "people_refresh": True,
        "search_refresh": False,
        "legbot_replica": True,
    },
    "chambers": TWO_HOUSES,
    "timezone": _core_tz("pa"),
}
EXPECTED_NE = {
    "name": "Somewhere",
    "status": "scraping",
    "archive": False,
    "enrollment": {
        "people_refresh": True,
        "search_refresh": False,
        "legbot_replica": False,
    },
    "chambers": TWO_HOUSES,
    "timezone": _core_tz("ne"),
}


def test_a_manifest_with_tier_and_archive_scheduled_is_served_without_tier(
    client, tmp_path, monkeypatch
):
    """OPEN-520: today's manifest shape (tier, archive.scheduled) answers 200, and tier is no longer served."""
    served = _serve(
        client,
        tmp_path,
        monkeypatch,
        {
            "pa": _entry(tier="primary", scheduled=True),
            "ne": _entry(
                "scraping",
                tier="secondary",
                archive=False,
                scheduled=False,
                legbot_replica=False,
            ),
        },
    )
    assert served == {"pa": EXPECTED_PA, "ne": EXPECTED_NE}


def test_a_manifest_without_tier_or_archive_scheduled_is_served(
    client, tmp_path, monkeypatch
):
    """OPEN-520: the shape after OPEN-521 (no tier, no archive.scheduled) answers 200 with the same content, not 503."""
    served = _serve(
        client,
        tmp_path,
        monkeypatch,
        {
            "pa": _entry(tier=None),
            "ne": _entry("scraping", tier=None, archive=False, legbot_replica=False),
        },
    )
    assert served == {"pa": EXPECTED_PA, "ne": EXPECTED_NE}


def test_a_manifest_with_or_without_the_retired_replica_routing_field_is_served(
    client, tmp_path, monkeypatch
):
    """OPEN-1329: replica_routing is being removed from the manifest. Without it the answer is 200 and has no such key;
    an older manifest that still carries it is also 200 (every boolean in `enrollment:` is passed through, no 503)."""
    without = _serve(client, tmp_path, monkeypatch, {"pa": _entry(tier=None)})
    assert "replica_routing" not in without["pa"]["enrollment"]
    assert without["pa"] == EXPECTED_PA
    with_field = _serve(
        client, tmp_path, monkeypatch, {"pa": _entry(tier=None, replica_routing=True)}
    )
    assert with_field["pa"]["enrollment"] == {
        **EXPECTED_PA["enrollment"],
        "replica_routing": True,
    }


def test_a_changed_file_is_picked_up_without_a_restart(client, manifest):
    assert client.get(URL).json()["jurisdictions"]["nc"]["status"] == "probing"
    manifest.write_text(yaml.safe_dump({"nc": _entry("live")}))
    os.utime(manifest, (time.time() + 5, time.time() + 5))
    assert client.get(URL).json()["jurisdictions"]["nc"]["status"] == "live"


def test_a_file_replaced_by_rename_the_way_git_pull_does_is_picked_up(client, manifest):
    """OPEN-483: `git pull` writes a temp file and renames it over the old one (a new inode). Served through a DIRECTORY
    mount (ddp-open-states deploy/manifest/) that is what api-v3 sees, and the loader must answer with the new list."""
    first = client.get(URL).json()
    assert first["jurisdictions"]["nc"]["status"] == "probing"
    replacement = manifest.with_name("jurisdictions.yaml.new")
    replacement.write_text(
        yaml.safe_dump({"nc": _entry("live"), "pa": _entry("scraping")})
    )
    os.utime(replacement, (time.time() + 7, time.time() + 7))
    inode_before = manifest.stat().st_ino
    os.replace(replacement, manifest)
    assert (
        manifest.stat().st_ino != inode_before
    )  # a real replace, not an edit in place
    second = client.get(URL).json()
    assert (
        second["jurisdictions"]["nc"]["status"] == "live"
        and "pa" in second["jurisdictions"]
    )
    assert second["manifest_mtime"] != first["manifest_mtime"]


def test_the_loader_trusts_the_modification_time_alone(client, manifest):
    """The contract deploy/sync-manifest.sh relies on (OPEN-483): changed content with the SAME modification time is not
    re-read, so the sync script gives a changed copy a new time; a new time is re-read at once."""
    pinned = time.time() - 3600
    os.utime(manifest, (pinned, pinned))
    ddp_enrollment._cache.clear()
    assert client.get(URL).json()["jurisdictions"]["nc"]["status"] == "probing"
    manifest.write_text(yaml.safe_dump({"nc": _entry("live")}))
    os.utime(manifest, (pinned, pinned))  # same time, different content
    assert (
        client.get(URL).json()["jurisdictions"]["nc"]["status"] == "probing"
    )  # still the cached list
    os.utime(
        manifest, (pinned + 1, pinned + 1)
    )  # what the sync script's time bump does
    assert client.get(URL).json()["jurisdictions"]["nc"]["status"] == "live"


def test_a_missing_manifest_is_503_naming_the_reason_not_an_empty_list(
    client, tmp_path, monkeypatch
):
    monkeypatch.setenv(ddp_enrollment.MANIFEST_ENV, str(tmp_path / "nope.yaml"))
    ddp_enrollment._cache.clear()
    response = client.get(URL)
    assert response.status_code == 503
    assert "jurisdiction manifest unavailable" in response.json()["detail"]


@pytest.mark.parametrize(
    "text",
    [
        "not: [valid",
        "just a string",
        "{}",
        yaml.safe_dump({"nc": {"name": "x"}}),
        yaml.safe_dump({"nc": _entry(legbot_replica="yes")}),
    ],
)
def test_an_unreadable_or_misshapen_manifest_is_503(
    client, tmp_path, monkeypatch, text
):
    path = tmp_path / "bad.yaml"
    path.write_text(text)
    monkeypatch.setenv(ddp_enrollment.MANIFEST_ENV, str(path))
    ddp_enrollment._cache.clear()
    assert client.get(URL).status_code == 503


def test_the_route_is_in_the_openapi_schema(client):
    assert URL in client.get("/openapi.json").json()["paths"]


# --- OPEN-544: no actions block; BROKER-482/494: nothing Voatz ----------------------------------------------------


@pytest.mark.parametrize(
    "actions",
    [
        {"newest_first": True},
        {"newest_first": False},
        # a wrong shape is ignored too: the block is not read at all
        {"newest_first": "yes"},
        {},
        "not a block",
    ],
)
def test_a_stray_actions_block_is_never_served(client, tmp_path, monkeypatch, actions):
    """OPEN-544: `actions.newest_first` is gone from the manifest and the broker no longer reads it. A block left in an
    older copy of the manifest on a host is ignored whatever it holds: no key in the answer, and never a 503."""
    entry = _entry(tier=None)
    entry["actions"] = actions
    served = _serve(client, tmp_path, monkeypatch, {"pa": entry})
    assert served == {"pa": EXPECTED_PA}


@pytest.mark.parametrize(
    "voatz",
    [
        {"test_precinct": "FEDERAL-TEST"},
        {"test_precinct": "FEDERAL-TEST", "creator_id": 999000001},  # made up
        {"test_precinct": 12},
        {},
        "not a block",
    ],
)
def test_a_voatz_block_in_the_manifest_is_never_served(
    client, tmp_path, monkeypatch, voatz
):
    """BROKER-494: api-v3 serves only OpenStates data; Voatz values (the test precinct, and the private creator id of
    BROKER-482) live in AWS Secrets Manager, read by the broker. A stray block in a manifest (an older copy on a host)
    is ignored whatever it holds: neither a key nor a value appears in the answer, and it is never a 503."""
    entry = _entry(tier=None)
    entry["voatz"] = voatz
    path = tmp_path / "jurisdictions.yaml"
    path.write_text(yaml.safe_dump({"us": entry}))
    monkeypatch.setenv(ddp_enrollment.MANIFEST_ENV, str(path))
    ddp_enrollment._cache.clear()
    response = client.get(URL)
    assert response.status_code == 200
    assert response.json()["jurisdictions"]["us"] == EXPECTED_PA
    for text in ("voatz", "test_precinct", "FEDERAL-TEST", "creator_id", "999000001"):
        assert text not in response.text


# --- OPEN-556: chamber names and the one-house flag ---------------------------------------------------------------


def test_serves_each_legislatures_own_chamber_names(client, tmp_path, monkeypatch):
    """OPEN-556: the manifest's `chambers` block is served as it is: an Assembly, a House of Delegates, and Nebraska's
    one house (its one name in `upper`, `lower` null)."""
    nv, va, ne = _entry(), _entry(), _entry()
    nv["chambers"] = {"unicameral": False, "upper": "Senate", "lower": "Assembly"}
    va["chambers"] = {
        "unicameral": False,
        "upper": "Senate",
        "lower": "House of Delegates",
    }
    ne["chambers"] = {"unicameral": True, "upper": "Legislature", "lower": None}
    served = _serve(client, tmp_path, monkeypatch, {"nv": nv, "va": va, "ne": ne})
    assert served["nv"]["chambers"] == {
        "unicameral": False,
        "upper": "Senate",
        "lower": "Assembly",
    }
    assert served["va"]["chambers"] == {
        "unicameral": False,
        "upper": "Senate",
        "lower": "House of Delegates",
    }
    assert served["ne"]["chambers"] == {
        "unicameral": True,
        "upper": "Legislature",
        "lower": None,
    }


@pytest.mark.parametrize(
    "chambers",
    [
        None,  # no block at all: an older manifest copy
        {"upper": "Senate", "lower": "House of Representatives"},
        {"unicameral": "no", "upper": "Senate", "lower": "House of Representatives"},
        {"unicameral": False, "upper": None, "lower": "House of Representatives"},
        {"unicameral": False, "upper": "Senate", "lower": 7},
    ],
)
def test_a_missing_or_misshapen_chambers_block_is_503(
    client, tmp_path, monkeypatch, chambers
):
    """OPEN-556: the manifest's validator requires the block on every entry, so one without it is not the expected
    shape: 503 naming the reason, never an answer without the names."""
    entry = _entry(tier=None)
    if chambers is None:
        del entry["chambers"]
    else:
        entry["chambers"] = chambers
    path = tmp_path / "jurisdictions.yaml"
    path.write_text(yaml.safe_dump({"ne": entry}))
    monkeypatch.setenv(ddp_enrollment.MANIFEST_ENV, str(path))
    ddp_enrollment._cache.clear()
    response = client.get(URL)
    assert response.status_code == 503
    assert "'ne' is not in the expected shape" in response.json()["detail"]


# --- OPEN-1641: a jurisdiction's map layers and seat names (manifest `layers:`, ddp-open-states OPEN-1640) ---

DC_LAYERS = [
    {
        "id": "council",
        "label": "Council wards",
        "id_pattern": "^DC000(?P<n>[1-8])C$",
        "drawn": [f"DC000{n}C" for n in range(1, 9)],
        "seat_label": "Ward {n}",
        "shared_seat": {"id": "DC0000C", "label": "At-large"},
    }
]
COUNCIL = {"unicameral": True, "upper": "Council", "lower": None}


def _dc_entry(layers):
    entry = _entry("probing", tier=None)
    entry["chambers"] = dict(COUNCIL)
    if layers is not None:
        entry["layers"] = layers
    return entry


def test_layers_are_served_for_the_jurisdiction_that_has_them_and_absent_for_the_others(
    client, tmp_path, monkeypatch
):
    served = _serve(
        client,
        tmp_path,
        monkeypatch,
        {"dc": _dc_entry(DC_LAYERS), "nc": _entry(tier=None)},
    )
    assert served["dc"]["layers"] == DC_LAYERS  # as written, in the manifest's order
    assert served["dc"]["chambers"] == COUNCIL  # `lower: null` is still served
    assert "layers" not in served["nc"]  # absent, not null
    assert set(served["nc"]) == {
        "name",
        "status",
        "archive",
        "enrollment",
        "chambers",
        "timezone",
    }


def test_a_layer_without_a_shared_seat_has_no_shared_seat_key(
    client, tmp_path, monkeypatch
):
    layer = dict(DC_LAYERS[0])
    del layer["shared_seat"]
    served = _serve(client, tmp_path, monkeypatch, {"dc": _dc_entry([layer])})
    assert served["dc"]["layers"] == [layer]
    assert "shared_seat" not in served["dc"]["layers"][0]


def test_a_layers_null_or_an_entry_without_it_serves_no_layers_key(
    client, tmp_path, monkeypatch
):
    entry = _dc_entry(None)
    entry["layers"] = None
    served = _serve(client, tmp_path, monkeypatch, {"dc": entry})
    assert "layers" not in served["dc"]


@pytest.mark.parametrize(
    "layers",
    [
        "council",
        ["council"],
        [{k: v for k, v in DC_LAYERS[0].items() if k != "label"}],
        [dict(DC_LAYERS[0], drawn="DC0001C")],
        [dict(DC_LAYERS[0], drawn=["DC0001C", 2])],
        [dict(DC_LAYERS[0], seat_label=3)],
        [dict(DC_LAYERS[0], shared_seat={"id": "DC0000C"})],
        [dict(DC_LAYERS[0], shared_seat="DC0000C")],
    ],
)
def test_a_misshapen_layers_block_is_503(client, tmp_path, monkeypatch, layers):
    path = tmp_path / "jurisdictions.yaml"
    path.write_text(yaml.safe_dump({"dc": _dc_entry(layers)}))
    monkeypatch.setenv(ddp_enrollment.MANIFEST_ENV, str(path))
    ddp_enrollment._cache.clear()
    response = client.get(URL)
    assert response.status_code == 503
    assert "'dc' is not in the expected shape" in response.json()["detail"]


def test_the_real_manifest_serves_dc_layers():
    """Reads ddp-open-states' own jurisdictions.yaml when it sits next to this checkout (skipped otherwise): D.C.'s
    wards are drawn and the at-large seat is not."""
    path = os.environ.get("DDP_REAL_MANIFEST")
    if not path or not os.path.exists(path):
        pytest.skip("DDP_REAL_MANIFEST not set")
    _, parsed = ddp_enrollment._load(path)
    (layer,) = parsed["dc"]["layers"]
    assert layer["drawn"] == [f"DC000{n}C" for n in range(1, 9)]
    assert layer["shared_seat"]["id"] == "DC0000C"
    assert all("layers" not in row for code, row in parsed.items() if code != "dc")


# --- OPEN-1688: `timezone` is openstates-core's capital_tz --------------------------------------------------------


def test_every_place_core_knows_is_served_its_cores_capital_tz(
    client, tmp_path, monkeypatch
):
    """Every real state-code key in core (and `us`, US Congress) is served core's own `capital_tz`, including `or` and
    `in`, whose core modules are named or_/in_ because the words are Python keywords."""
    codes = sorted(a.lower() for a in STATES_BY_ABBR)
    assert {"or", "in", "us", "nc"} <= set(codes)
    served = _serve(client, tmp_path, monkeypatch, {c: _entry() for c in codes})
    assert set(served) == set(codes)
    for code in codes:
        assert served[code]["timezone"] == STATES_BY_ABBR[code.upper()].capital_tz


@pytest.mark.parametrize("code", ["or", "in", "us"])
def test_or_in_and_us_resolve_to_a_zone(client, tmp_path, monkeypatch, code):
    served = _serve(client, tmp_path, monkeypatch, {code: _entry()})
    assert served[code]["timezone"] == _core_tz(code)
    assert "/" in served[code]["timezone"]  # an IANA name such as America/Chicago


def test_the_manifest_key_may_be_upper_case(client, tmp_path, monkeypatch):
    served = _serve(client, tmp_path, monkeypatch, {"OR": _entry()})
    assert served["or"]["timezone"] == _core_tz("or")


def test_a_place_core_does_not_know_has_no_timezone_and_the_route_still_answers(
    client, tmp_path, monkeypatch
):
    """An unknown key (a local government, an old manifest) is served as before, without the key (not null), and the
    places beside it keep theirs."""
    served = _serve(
        client,
        tmp_path,
        monkeypatch,
        {"zz-not-a-place": _entry(), "nc": _entry()},
    )
    assert "timezone" not in served["zz-not-a-place"]
    assert set(served["zz-not-a-place"]) == {
        "name",
        "status",
        "archive",
        "enrollment",
        "chambers",
    }
    assert served["nc"]["timezone"] == _core_tz("nc")


def test_the_timezone_field_is_in_the_openapi_schema(client):
    schema = client.get("/openapi.json").json()["components"]["schemas"]
    assert "timezone" in schema["JurisdictionEnrollment"]["properties"]


def test_capital_tz_is_none_for_an_unknown_key():
    """Pure unit: the lookup itself, no route and no manifest."""
    assert ddp_enrollment._capital_tz("zz-not-a-place") is None
    assert ddp_enrollment._capital_tz("") is None
    assert ddp_enrollment._capital_tz("nc") == lookup(abbr="nc").capital_tz


# --- the manifest's `embedding_sessions` list (SYNC-267 / OPEN-1724) ---------------------------------------------

REAL_TRIMMED = os.path.join(
    os.path.dirname(__file__), "data", "ddp_manifest_with_embedding_sessions.yaml"
)


def test_the_current_manifest_with_embedding_sessions_lists_is_served(
    client, monkeypatch
):
    """The manifest as ddp-open-states has it (a trimmed copy: nc, dc, mt, ct have a list, us and wa have none) answered
    503 'non-boolean enrollment value' from 12-15 18:00 UTC until this fix. The list is not served: `enrollment` stays
    booleans only."""
    monkeypatch.setenv(ddp_enrollment.MANIFEST_ENV, REAL_TRIMMED)
    ddp_enrollment._cache.clear()
    response = client.get(URL)
    assert response.status_code == 200
    rows = response.json()["jurisdictions"]
    assert set(rows) == {"nc", "dc", "mt", "ct", "us", "wa"}
    for row in rows.values():
        assert "embedding_sessions" not in row["enrollment"]
        assert row["enrollment"] and all(
            isinstance(v, bool) for v in row["enrollment"].values()
        )
    assert rows["nc"]["enrollment"]["embedding"] is True
    assert rows["dc"]["layers"] and "layers" not in rows["nc"]


@pytest.mark.parametrize(
    "value", [None, ["2027"], ["2025", "2025E1"]], ids=["null", "one", "two"]
)
def test_embedding_sessions_null_or_a_list_of_text_is_accepted(
    client, tmp_path, monkeypatch, value
):
    path = tmp_path / "ok.yaml"
    path.write_text(
        yaml.safe_dump({"nc": _entry(embedding=True, embedding_sessions=value)})
    )
    monkeypatch.setenv(ddp_enrollment.MANIFEST_ENV, str(path))
    ddp_enrollment._cache.clear()
    response = client.get(URL)
    assert response.status_code == 200
    assert (
        "embedding_sessions" not in response.json()["jurisdictions"]["nc"]["enrollment"]
    )


@pytest.mark.parametrize(
    "value", ["2027", True, 2027, [2027], ["2027", None], {"a": 1}]
)
def test_a_misshapen_embedding_sessions_is_still_503(
    client, tmp_path, monkeypatch, value
):
    path = tmp_path / "bad.yaml"
    path.write_text(
        yaml.safe_dump({"nc": _entry(embedding=True, embedding_sessions=value)})
    )
    monkeypatch.setenv(ddp_enrollment.MANIFEST_ENV, str(path))
    ddp_enrollment._cache.clear()
    response = client.get(URL)
    assert response.status_code == 503
    assert "embedding_sessions" in response.json()["detail"]


def test_another_non_boolean_enrollment_value_is_still_503(
    client, tmp_path, monkeypatch
):
    """The list is allowed for that one key only."""
    path = tmp_path / "bad.yaml"
    path.write_text(
        yaml.safe_dump(
            {"nc": _entry(embedding_sessions=["2027"], search_refresh=["x"])}
        )
    )
    monkeypatch.setenv(ddp_enrollment.MANIFEST_ENV, str(path))
    ddp_enrollment._cache.clear()
    response = client.get(URL)
    assert response.status_code == 503
    assert "non-boolean enrollment value" in response.json()["detail"]
