"""The per-model table: one row per family, one resolver, no branch elsewhere.

``test_model_decisions_pinned.py`` holds the camera client to the answers it
gave before this table existed. This file is about the table itself: each
known model's row, that the resolver answers as four separate lists would
for any id at all, and - by walking the package source - that no model id is
spelled anywhere else, which is how a new per-model branch would start.
"""

from __future__ import annotations

import ast
import dataclasses
import itertools
import os
import re
import types

import pytest

from aidot_cameras.camera import model_profiles
from aidot_cameras.camera.model_profiles import (
    GENERIC_PROFILE,
    MODEL_PROFILES,
    ModelProfile,
    model_profile_of,
    plain_rtp_families,
    resolve_model_profile,
)
from tests.ast_guards import package_modules

PKG = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "aidot_cameras"
)
REPO = os.path.dirname(PKG)
TABLE_MODULE = os.path.join("aidot_cameras", "camera", "model_profiles.py")

# The rules as four separate lists, each asked of the id on its own, the way
# they were written before the table - except that all four now match the
# family by substring. The last two used to match the whole id
# "LK.IPC.A001064", which left a revision suffix without them. (The last
# six came with the table; no list was ever kept for them.)
_WAS_BATTERY = ("A001513", "A001108", "A001360")
_WAS_PLAIN_RTP = ("A001064", "A001513")
_WAS_NO_DATACHANNEL = ("A001064",)
_WAS_NO_FAST_LIVEPLAY = ("A001064",)


def _as_it_was(model_id) -> dict[str, object]:
    model = model_id or ""
    return {
        "battery": any(m in model for m in _WAS_BATTERY),
        "plain_rtp": any(m in model for m in _WAS_PLAIN_RTP),
        "offer_datachannel": not any(m in model for m in _WAS_NO_DATACHANNEL),
        "sdes_fast_liveplay": not any(m in model for m in _WAS_NO_FAST_LIVEPLAY),
        "power_switch": "A001513" not in model,
        "loudest_over_range": "A001513" in model,
        "color_night_vision": "A001064" in model,
        "package_detection": "A000088" not in model,
        "quality_on_sub_stream": "A001513" not in model,
        "talk_lead_ms": 250 if "A001064" in model else 0,
        "detection_zone_switch": "A000088" in model,
        "record_now": "A000088" in model or "A001064" in model,
    }


def _decisions(profile: ModelProfile) -> dict[str, object]:
    return {
        "battery": profile.battery,
        "plain_rtp": profile.plain_rtp,
        "offer_datachannel": profile.offer_datachannel,
        "sdes_fast_liveplay": profile.sdes_fast_liveplay,
        "power_switch": profile.power_switch,
        "loudest_over_range": profile.loudest_over_range,
        "color_night_vision": profile.color_night_vision,
        "package_detection": profile.package_detection,
        "quality_on_sub_stream": profile.quality_on_sub_stream,
        "talk_lead_ms": profile.talk_lead_ms,
        "detection_zone_switch": profile.detection_zone_switch,
        "record_now": profile.record_now,
    }


def _d(
    battery=False,
    plain_rtp=False,
    offer_datachannel=True,
    sdes_fast_liveplay=True,
    power_switch=True,
    loudest_over_range=False,
    color_night_vision=False,
    package_detection=True,
    quality_on_sub_stream=True,
    talk_lead_ms=0,
    detection_zone_switch=False,
    record_now=False,
):
    return {
        "battery": battery,
        "plain_rtp": plain_rtp,
        "offer_datachannel": offer_datachannel,
        "sdes_fast_liveplay": sdes_fast_liveplay,
        "power_switch": power_switch,
        "loudest_over_range": loudest_over_range,
        "color_night_vision": color_night_vision,
        "package_detection": package_detection,
        "quality_on_sub_stream": quality_on_sub_stream,
        "talk_lead_ms": talk_lead_ms,
        "detection_zone_switch": detection_zone_switch,
        "record_now": record_now,
    }


# --- each known model, a revision suffix, an unknown camera ------------------ #

_A001513 = _d(
    battery=True,
    plain_rtp=True,
    power_switch=False,
    loudest_over_range=True,
    quality_on_sub_stream=False,
)
_A001064 = _d(
    plain_rtp=True,
    offer_datachannel=False,
    sdes_fast_liveplay=False,
    color_night_vision=True,
    talk_lead_ms=250,
    record_now=True,
)
_A000088 = _d(package_detection=False, detection_zone_switch=True, record_now=True)
PINNED = {
    "LK.IPC.A000088": _A000088,
    "LK.IPC.A000088-1": _A000088,
    "LK.IPC.A001513": _A001513,
    "LK.IPC.A001513-1": _A001513,
    "LK.IPC.A001064": _A001064,
    # A revision suffix gets every A001064 rule, as it does in each family.
    "LK.IPC.A001064-1": _A001064,
    "LK.IPC.A001108": _d(battery=True),
    "LK.IPC.A001108-1": _d(battery=True),
    "LK.IPC.A001360": _d(battery=True),
    "LK.IPC.A001360-1": _d(battery=True),
    "LK.IPC.A009999": _d(),
    "": _d(),
    None: _d(),
}


@pytest.mark.parametrize("model", PINNED, ids=[repr(m) for m in PINNED])
def test_pinned_decisions(model):
    assert _decisions(resolve_model_profile(model)) == PINNED[model]
    # The literal table above and the old rules agree with each other too.
    assert _as_it_was(model) == PINNED[model]


@pytest.mark.parametrize(
    "model, family",
    [
        ("LK.IPC.A000088", "A000088"),
        ("LK.IPC.A000088-1", "A000088"),
        ("LK.IPC.A001513", "A001513"),
        ("LK.IPC.A001513-1", "A001513"),
        ("LK.IPC.A001064", "A001064"),
        ("LK.IPC.A001064-1", "A001064"),
        ("LK.IPC.A001108", "A001108"),
        ("LK.IPC.A001360", "A001360"),
    ],
)
def test_a_known_id_resolves_to_a_row_of_the_table(model, family):
    profile = resolve_model_profile(model)
    assert profile.family == family
    assert any(profile is row for row in MODEL_PROFILES)


@pytest.mark.parametrize("model", ["LK.IPC.A009999", "LK.LIGHT.B000001", "", None])
def test_an_unknown_id_resolves_to_the_generic_profile(model):
    assert resolve_model_profile(model) is GENERIC_PROFILE


def test_the_generic_profile_is_the_dataclass_defaults():
    assert GENERIC_PROFILE == ModelProfile(family="")
    assert _decisions(GENERIC_PROFILE) == _d()


def test_a_value_that_is_not_a_string_is_no_model():
    # A test double's attribute, not anything the cloud sends.
    for value in (0, 5, object(), ["LK.IPC.A001513"], b"LK.IPC.A001513"):
        assert resolve_model_profile(value) is GENERIC_PROFILE


# --- the resolver against the old rules, for any id -------------------------- #

_TOKENS = ("A000088", "A001513", "A001064", "A001108", "A001360", "A009999")


def _corpus() -> list:
    ids: set = {None, "", "LK.IPC.", "IPC", "A00151", "001513", "LK.IPC.A0015130"}
    decorated = set()
    for token in _TOKENS:
        for prefix in ("", "LK.IPC.", "lk.ipc.", "LK.LIGHT.", "X", " "):
            for suffix in ("", "-1", "-12", "B", ".", " ", "\n"):
                decorated.add(prefix + token + suffix)
        decorated.add(token.lower())
        decorated.add("LK.IPC." + token.lower())
        decorated.add("LK.IPC." + token[:-1])
        decorated.add("LK.IPC." + token[1:])
    ids |= decorated
    # Ids that name two or three families, in every order.
    full = ["LK.IPC." + t for t in _TOKENS]
    for n in (2, 3):
        for combo in itertools.permutations(full, n):
            ids.add("".join(combo))
            ids.add("/".join(combo))
    for a, b in itertools.permutations(_TOKENS, 2):
        ids.add(a + b)
    return sorted(ids, key=repr)


def test_the_resolver_answers_as_the_separate_lists_did():
    corpus = _corpus()
    assert len(corpus) > 500
    wrong = {
        model: (_decisions(resolve_model_profile(model)), _as_it_was(model))
        for model in corpus
        if _decisions(resolve_model_profile(model)) != _as_it_was(model)
    }
    assert wrong == {}


def test_the_old_rules_named_here_are_the_table():
    # Each list this file keeps for comparison, read back out of the table, so
    # a row added or changed has to be a decision someone made on purpose.
    rows = MODEL_PROFILES
    assert {p.family for p in rows if p.battery} == set(_WAS_BATTERY)
    assert {p.family for p in rows if p.plain_rtp} == set(_WAS_PLAIN_RTP)
    assert {p.family for p in rows if not p.offer_datachannel} == set(
        _WAS_NO_DATACHANNEL
    )
    assert {p.family for p in rows if not p.sdes_fast_liveplay} == set(
        _WAS_NO_FAST_LIVEPLAY
    )


@pytest.mark.parametrize("suffix", ["", "-1", "-12", "B"])
def test_a_revision_of_the_ptz_gets_every_ptz_rule(suffix):
    # Two of them used to match the whole id only, so a suffixed A001064 was
    # offered a data channel and allowed fast-liveplay.
    profile = resolve_model_profile("LK.IPC.A001064" + suffix)
    assert _decisions(profile) == _d(
        plain_rtp=True,
        offer_datachannel=False,
        sdes_fast_liveplay=False,
        color_night_vision=True,
        talk_lead_ms=250,
        record_now=True,
    )


def test_no_row_is_for_one_whole_id():
    # A rule written against a whole id is how the PTZ's revisions were left
    # out; the table has no way to say it.
    assert "exact_id" not in {f.name for f in dataclasses.fields(ModelProfile)}


# --- the shape of the table --------------------------------------------------- #


def test_profiles_are_frozen():
    with pytest.raises(dataclasses.FrozenInstanceError):
        GENERIC_PROFILE.battery = True  # type: ignore[misc]
    assert isinstance(MODEL_PROFILES, tuple)


def test_every_field_is_a_decision_or_part_of_the_match():
    names = {f.name for f in dataclasses.fields(ModelProfile)}
    assert names == {"family", *_d()}
    for row in MODEL_PROFILES:
        for name in _d():
            kind = int if name == "talk_lead_ms" else bool  # the one length
            assert type(getattr(row, name)) is kind, (row.family, name)


def test_rows_are_well_formed():
    token = re.compile(r"A\d{6}")
    seen = set()
    for row in MODEL_PROFILES:
        assert token.fullmatch(row.family), row
        assert row.family not in seen, row.family
        seen.add(row.family)
    families = {p.family for p in MODEL_PROFILES}
    # No family token contains another, so a real id selects one row.
    for a, b in itertools.permutations(sorted(families), 2):
        assert a not in b


def test_every_family_in_the_table_is_in_the_supported_cameras_doc():
    with open(os.path.join(REPO, "docs", "CAMERAS.md"), encoding="utf-8") as fh:
        doc = fh.read()
    start = doc.index("## Supported cameras")
    table = doc[start : doc.index("\n## ", start + 1)]
    rows = [line for line in table.splitlines() if line.startswith("| A0")]
    documented = set(re.findall(r"A\d{6}", " ".join(r.split("|")[1] for r in rows)))
    assert documented == {p.family for p in MODEL_PROFILES}
    assert "aidot_cameras/camera/model_profiles.py" in table


def test_plain_rtp_families_is_sorted_and_names_each_family_once():
    assert plain_rtp_families() == ("A001064", "A001513")


def test_model_profile_of_reads_the_client_info():
    cam = types.SimpleNamespace(info=types.SimpleNamespace(model_id="LK.IPC.A001513"))
    assert model_profile_of(cam).family == "A001513"
    assert model_profile_of(types.SimpleNamespace()) is GENERIC_PROFILE
    assert model_profile_of(types.SimpleNamespace(info=None)) is GENERIC_PROFILE
    assert (
        model_profile_of(types.SimpleNamespace(info=types.SimpleNamespace()))
        is GENERIC_PROFILE
    )


# --- no model id anywhere else in the package -------------------------------- #

# A string literal with no whitespace that carries a model token (A + six
# digits) or the id prefix is an id used as data: a set member, a comparison,
# a prefix test. Prose that mentions a model (a log line, a docstring) has
# spaces and is not matched. "IPC" alone is not matched either: that is
# const.is_camera_model, the camera-or-not test, which is not per model.
_BARE_MODEL_ID = re.compile(r"A\d{6}|LK\.IPC", re.IGNORECASE)


def _bare_model_ids(tree: ast.AST) -> list[tuple[int, str]]:
    return [
        (node.lineno, node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and not re.search(r"\s", node.value)
        and _BARE_MODEL_ID.search(node.value)
    ]


def _package_modules() -> list[tuple[str, str]]:
    """(path relative to the repo, source) for every module in the package,
    the vendored tree excluded."""
    return [
        (os.path.relpath(p, REPO), p.read_text(encoding="utf-8"))
        for p in package_modules()
    ]


def test_no_model_id_is_spelled_outside_the_table():
    found = {
        rel: hits
        for rel, source in _package_modules()
        if rel != TABLE_MODULE and (hits := _bare_model_ids(ast.parse(source)))
    }
    assert found == {}, (
        "a model id as a string literal outside "
        f"{TABLE_MODULE}: {found}. A per-model decision is a field of "
        "ModelProfile and a row of MODEL_PROFILES, read through "
        "model_profile_of()."
    )


def test_the_walk_sees_the_table_and_would_see_a_stray_id():
    # The walk is not vacuous: it reads the table module and finds its ids...
    modules = dict(_package_modules())
    assert len(modules) > 30
    in_table = {v for _line, v in _bare_model_ids(ast.parse(modules[TABLE_MODULE]))}
    assert in_table == {p.family for p in MODEL_PROFILES}
    # ...and it catches each way the old code spelled a branch, and not prose.
    stray = (
        "S = frozenset({'LK.IPC.A001064'})\n"
        "def f(model):\n"
        "    '''Docstring naming the A001513 and LK.IPC.A001064 in a sentence.'''\n"
        "    log('patched: A000088 high-port-only')\n"
        "    if 'A001513' in model or model.startswith('lk.ipc.'):\n"
        "        return model == 'A001108-1'\n"
    )
    assert [v for _line, v in _bare_model_ids(ast.parse(stray))] == [
        "LK.IPC.A001064",
        "A001513",
        "lk.ipc.",
        "A001108-1",
    ]


def test_the_table_module_imports_nothing_from_the_package():
    # It is read from the open paths and the client; it must stay a leaf.
    tree = ast.parse(dict(_package_modules())[TABLE_MODULE])
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert node.level == 0 and not (node.module or "").startswith("aidot")
        elif isinstance(node, ast.Import):
            assert not any(a.name.startswith("aidot") for a in node.names)
    assert model_profiles.__name__ == "aidot_cameras.camera.model_profiles"
