"""Every setting has a tier, and an escape hatch has a review date.

The registry test keeps the inventory honest on the way in: a variable cannot
be read without being registered and documented. This file is the way out.
An escape hatch (a variable that only turns a fix or a default-on behaviour
off, or restores one the library has moved on from) records the release it
first shipped in and is reviewed ``settings.REVIEW_AFTER_MINORS`` minor
versions later. ``test_no_escape_hatch_is_past_its_review`` is the rule: it
fails on the commit that moves the version in pyproject.toml to a review
point, and stays failing until each variable it names is deprecated or given
a ``Keep`` with a reason and a version to look again at. The rule is written
up in docs/RELEASING.md under "Retiring settings".
"""

from __future__ import annotations

import dataclasses
import os
import re
import tomllib

import pytest

from aidot_cameras import settings
from aidot_cameras.settings import DEPLOYMENT, ESCAPE_HATCH, EXPERIMENT, TUNING, Keep

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _read(rel: str) -> str:
    with open(os.path.join(ROOT, rel), encoding="utf-8") as fh:
        return fh.read()


def _library_version() -> str:
    return tomllib.loads(_read("pyproject.toml"))["project"]["version"]


def _hatches(live_only: bool = False) -> "list[settings.Knob]":
    return [
        k
        for k in settings.KNOBS.values()
        if k.tier == ESCAPE_HATCH and not (live_only and k.deprecated)
    ]


def _minor(at: "tuple[int, int]") -> str:
    return f"{at[0]}.{at[1]}"


# ------------------------------------------------------------- the registry


def test_every_knob_has_a_tier():
    untiered = sorted(n for n, k in settings.KNOBS.items() if k.tier is None)
    assert not untiered, (
        f"no tier: {untiered}. Give each Knob one of {settings.TIERS};"
        " the tiers are described at settings.TIERS"
    )
    unknown = {
        n: k.tier for n, k in settings.KNOBS.items() if k.tier not in settings.TIERS
    }
    assert not unknown, f"not a tier: {unknown}"


def test_every_tier_is_used():
    assert {k.tier for k in settings.KNOBS.values()} == set(settings.TIERS)


_RELEASE = re.compile(r"\d+\.\d+\.\d+((b|rc)\d+)?")


def test_an_escape_hatch_records_the_release_it_shipped_in():
    """As tagged, so it can be checked against ``git tag --contains``."""
    for knob in _hatches():
        assert knob.since is not None, (
            f"{knob.name}: an escape hatch needs since=, the first release it"
            " shipped in (git log -S<NAME> --reverse, then the first tag"
            " holding that commit)"
        )
        assert _RELEASE.fullmatch(knob.since), (knob.name, knob.since)


def test_a_keep_belongs_to_a_live_escape_hatch():
    for name, knob in settings.KNOBS.items():
        if knob.keep is None:
            continue
        assert knob.tier == ESCAPE_HATCH, f"{name}: only an escape hatch has a Keep"
        assert not knob.deprecated, f"{name}: deprecated, so there is nothing to keep"


def test_a_keep_says_why_and_names_a_later_version():
    now = settings.minor_of(_library_version())
    horizon = (now[0], now[1] + settings.REVIEW_AFTER_MINORS)
    for knob in settings.KNOBS.values():
        keep = knob.keep
        if keep is None:
            continue
        assert len(keep.reason.split()) >= 8, (
            f"{knob.name}: a Keep's reason is a sentence somebody can check"
            f" later, not {keep.reason!r}"
        )
        assert re.fullmatch(r"\d+\.\d+", keep.review), (knob.name, keep.review)
        first = settings.review_at(dataclasses.replace(knob, keep=None))
        again = settings.minor_of(keep.review)
        # A Keep answers a review that has come up: it is not a way to opt a
        # new hatch out before anybody has looked at it.
        assert first <= now, (
            f"{knob.name}: kept before its first review at {_minor(first)}"
        )
        assert again > first, (
            f"{knob.name}: review={keep.review} is not after its first"
            f" review at {_minor(first)}"
        )
        # And it is not a way to put the question off for good: the next look
        # is no further away than a hatch shipped today would get.
        assert again <= horizon or again == (now[0] + 1, 0), (
            f"{knob.name}: review={keep.review} is more than"
            f" {settings.REVIEW_AFTER_MINORS} minor versions ahead of"
            f" {_library_version()}"
        )


# ------------------------------------------------------------------ the rule


def test_no_escape_hatch_is_past_its_review():
    version = _library_version()
    due = settings.due_for_review(version)
    lines = [
        f"  {k.name} (shipped in {k.since}, due at"
        f" {_minor(settings.review_at(k))}"
        + (f"; kept last time because: {k.keep.reason}" if k.keep else "")
        + ")"
        for k in due
    ]
    assert not due, (
        f"{len(due)} escape hatch(es) are due for review at {version}:\n"
        + "\n".join(lines)
        + "\nFor each, in aidot_cameras/settings.py, either deprecate it"
        " (deprecated='what replaced it', and remove its read sites) or keep"
        " it (keep=Keep(reason='why it is still needed', review='X.Y')). See"
        ' "Retiring settings" in docs/RELEASING.md.'
    )


def _hatch(since: str, **kw) -> "dict[str, settings.Knob]":
    knob = settings.Knob(
        "AIDOT_X_HATCH", True, "bool_on", tier=ESCAPE_HATCH, since=since, **kw
    )
    return {knob.name: knob}


@pytest.mark.parametrize(
    "since, version, is_due",
    [
        ("1.5.8", "1.5.8", False),
        ("1.5.8", "1.5.99", False),  # a patch release never trips it
        ("1.5.8", "1.6.0", False),
        ("1.5.8", "1.6.31", False),
        ("1.5.8", "1.7.0", True),  # the commit that bumps the minor does
        ("1.5.8", "1.7.1", True),  # and it stays due until it is settled
        ("1.5.8", "1.9.0", True),
        ("1.5.8", "2.0.0", True),  # a new major is past every 1.x review
        ("1.5.0", "1.7.0", True),  # the patch it shipped in does not matter
        ("1.5.13", "1.6.9", False),
        ("1.5.13", "1.7.0", True),
    ],
)
def test_a_hatch_is_due_two_minor_versions_after_it_shipped(since, version, is_due):
    assert settings.REVIEW_AFTER_MINORS == 2
    assert bool(settings.due_for_review(version, _hatch(since))) is is_due


@pytest.mark.parametrize("since", ["0.10.0", "0.17.2", "1.0.0b23", "1.0.0rc19"])
def test_a_hatch_from_before_the_first_stable_release_counts_from_1_0(since):
    """0.x and the 1.0.0 betas and release candidates were all pre-releases of
    1.0.0, so none of them starts an earlier clock than 1.0.0 itself."""
    knob = _hatch(since)["AIDOT_X_HATCH"]
    assert settings.review_at(knob) == (1, 2)
    assert settings.review_at(_hatch("1.0.0")["AIDOT_X_HATCH"]) == (1, 2)
    assert not settings.due_for_review("1.1.9", _hatch(since))
    assert settings.due_for_review("1.2.0", _hatch(since))


def test_a_keep_moves_the_review_and_then_comes_due_again():
    kept = _hatch("1.0.0rc19", keep=Keep("it is still set by a consumer", "1.8"))
    assert settings.review_at(kept["AIDOT_X_HATCH"]) == (1, 8)
    assert not settings.due_for_review("1.7.4", kept)
    assert [k.name for k in settings.due_for_review("1.8.0", kept)] == ["AIDOT_X_HATCH"]


def test_a_deprecated_hatch_is_settled():
    gone = _hatch("1.0.0rc19", deprecated="the behaviour it restored is gone")
    assert settings.review_at(gone["AIDOT_X_HATCH"]) is None
    assert not settings.due_for_review("9.0.0", gone)


@pytest.mark.parametrize("tier", [DEPLOYMENT, TUNING, EXPERIMENT, None])
def test_the_other_tiers_are_not_on_the_clock(tier):
    knob = settings.Knob("AIDOT_X_OTHER", 5.0, "float", tier=tier, since="1.0.0")
    assert settings.review_at(knob) is None
    assert not settings.due_for_review("9.0.0", {knob.name: knob})


def test_a_hatch_without_its_release_cannot_be_scheduled():
    knob = settings.Knob("AIDOT_X_HATCH", True, "bool_on", tier=ESCAPE_HATCH)
    with pytest.raises(ValueError, match="AIDOT_X_HATCH"):
        settings.review_at(knob)


@pytest.mark.parametrize(
    "version, expected",
    [("1.5.13", (1, 5)), ("1.7", (1, 7)), ("1.0.0rc19", (1, 0)), ("0.10.0", (0, 10))],
)
def test_minor_of(version, expected):
    assert settings.minor_of(version) == expected


@pytest.mark.parametrize("version", ["", "1", "v1.5.0", "one.two"])
def test_minor_of_refuses_what_is_not_a_version(version):
    with pytest.raises(ValueError):
        settings.minor_of(version)


def test_the_rule_reaches_every_live_hatch_in_the_registry():
    """Guards the rule against passing because it looks at nothing: far enough
    ahead, every live escape hatch is due and nothing else is. The registry may
    hold none (AIDOT_SDES_TALK_FILL was the last), so one is added to it."""
    registry = {**settings.KNOBS, **_hatch("1.9.0")}
    due = settings.due_for_review("99.0.0", registry)
    assert due == [*_hatches(live_only=True), registry["AIDOT_X_HATCH"]]


# ------------------------------------------------------------------ the docs


def _tables(text: str) -> "list[tuple[list[str], list[list[str]]]]":
    """Every markdown table in ``text`` as (header cells, rows of cells)."""
    out: "list[tuple[list[str], list[list[str]]]]" = []
    lines = text.splitlines()
    i = 0
    while i < len(lines) - 1:
        if lines[i].startswith("|") and re.match(r"^\|( --- \|)+$", lines[i + 1]):
            header = [c.strip() for c in lines[i].strip("|").split("|")]
            rows = []
            i += 2
            while i < len(lines) and lines[i].startswith("|"):
                rows.append([c.strip() for c in lines[i].strip("|").split("|")])
                i += 1
            out.append((header, rows))
        else:
            i += 1
    return out


def _name(cell: str) -> str:
    m = re.fullmatch(r"`(AIDOT_[A-Z0-9_]+)`", cell)
    assert m, f"not a variable name: {cell!r}"
    return m.group(1)


def _readme_rows() -> "set[str]":
    return set(re.findall(r"^\| `(AIDOT_[A-Z0-9_]+)`", _read("README.md"), re.M))


def test_environment_md_shows_each_variable_with_its_tier():
    """The four reference tables carry a Tier column, held to the registry.
    Together with the README's tables they cover every knob once."""
    shown: "dict[str, str]" = {}
    for header, rows in _tables(_read("docs/ENVIRONMENT.md")):
        if header[:2] != ["Variable", "Tier"]:
            continue
        for row in rows:
            name = _name(row[0])
            assert name not in shown, f"{name} has two rows"
            shown[name] = row[1]
    wrong = {
        n: (t, settings.KNOBS[n].tier)
        for n, t in shown.items()
        if t != settings.KNOBS[n].tier
    }
    assert not wrong, f"docs/ENVIRONMENT.md tier differs from settings.py: {wrong}"
    assert set(shown) == set(settings.KNOBS) - _readme_rows()


def test_environment_md_lists_the_readme_variables_by_tier():
    """The README's own tables are left without a tier column, so
    docs/ENVIRONMENT.md says which tier each of its variables is in."""
    table = next(
        rows
        for header, rows in _tables(_read("docs/ENVIRONMENT.md"))
        if header == ["Tier", "Variables in the README"]
    )
    listed = {
        name: tier
        for tier, cell in table
        for name in re.findall(r"`(AIDOT_[A-Z0-9_]+)`", cell)
    }
    expected = {n: settings.KNOBS[n].tier for n in _readme_rows()}
    assert listed == expected


def test_environment_md_shows_each_escape_hatch_with_its_review():
    table = next(
        rows
        for header, rows in _tables(_read("docs/ENVIRONMENT.md"))
        if header[:3] == ["Escape hatch", "Shipped in", "Review at"]
    )
    shown = {_name(row[0]): (row[1], row[2]) for row in table}
    expected = {}
    for knob in _hatches():
        at = settings.review_at(knob)
        expected[knob.name] = (
            knob.since,
            "deprecated" if at is None else _minor(at),
        )
    assert shown == expected


def test_releasing_md_states_the_rule_with_the_number_the_code_uses():
    text = _read("docs/RELEASING.md")
    assert "\n## Retiring settings\n" in text
    assert f"`REVIEW_AFTER_MINORS` ({settings.REVIEW_AFTER_MINORS})" in text
