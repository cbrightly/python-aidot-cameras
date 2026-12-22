"""Every ``AIDOT_*`` environment variable the library reads, in one place.

Three things live here and nowhere else:

* **The inventory.** :data:`KNOBS` names every variable, its default, how it
  parses and, where it has one, the floor it is clamped to. A test walks the
  package source for ``AIDOT_...`` literals and fails on any name missing
  from this table, and fails on any name in this table missing from the README
  or ``docs/ENVIRONMENT.md``. Adding a knob means adding it here and
  documenting it, or the suite says so.

* **The parser.** :func:`read` turns a variable into a value with one set of
  rules for a malformed one. Before this there were four: a bare ``float()``
  that stopped the library importing on an empty value, a try/except that fell
  back on ``ValueError`` only, a finite-check that also caught ``nan`` (which
  had made two grace rules fire at once), and an ``if raw:`` that treated
  ``"0"`` as set. The union of their defensive cases is the rule now: unset,
  unparseable or non-finite is the default; below the floor is the floor. A
  rejected value is named once at DEBUG, so a typo leaves a trace.

* **The way out.** Every knob has a tier (:data:`TIERS`) saying why it
  exists, and the tier says how it leaves. An escape hatch, a knob that only
  turns a fix off or restores a behaviour the library has moved on from,
  records the version it first shipped in and comes up for review
  :data:`REVIEW_AFTER_MINORS` minor versions later (:func:`review_at`). The
  suite fails on the first version at which one is due
  (:func:`due_for_review`) until it is deprecated or given a :class:`Keep`: a
  written reason and the version to look again at. The rule is in
  ``docs/RELEASING.md``.

What this deliberately is **not**: a snapshot taken once at start-up. Several
knobs are documented as "read per open, so ``0`` takes effect without a
restart", and Home Assistant users rely on that. Callers that read at import
time keep doing so; callers that read per open keep doing so. Only the lookup
and the parsing moved.

The boolean knobs keep their conventions on purpose (see ``__main__``): one
that defaults on turns off only on a recognised falsy token (``bool_on``); one
that defaults off turns on only on a recognised truthy token (``bool_off``).
Three older shapes are registered as what they are rather than quietly
changed: ``bool_zero`` (anything but the literal ``"0"`` is on, so
``AIDOT_SERVE_RELAY=false`` has meant "on" since it shipped), ``bool_one``
(only the literal ``"1"`` is on) and ``bool_nonempty`` (any non-empty value
is on).

``env`` is injectable everywhere so a test never has to touch ``os.environ``.

Credentials are knobs like any other, marked ``secret``. A secret knob's value
is never logged by this module (a rejected value is named as ``<redacted>``)
and :func:`snapshot`, the one supported way to dump the effective settings for
a diagnostic, reports only whether it is set.
"""

from __future__ import annotations

import logging
import math
import os
import re
from dataclasses import dataclass
from typing import Any, Mapping, Optional

_LOGGER = logging.getLogger(__name__)

KINDS = (
    "float",
    "int",
    "bool_on",
    "bool_off",
    "bool_zero",
    "bool_one",
    "bool_nonempty",
    "bool_on_blank_off",
    "str",
    "list",
)
BOOL_KINDS = (
    "bool_on",
    "bool_off",
    "bool_zero",
    "bool_one",
    "bool_nonempty",
    "bool_on_blank_off",
)

_FALSY = ("0", "false", "no", "off")
_TRUTHY = ("1", "true", "yes", "on")

#: Why a knob exists. Each registered knob has exactly one.
#:
#: * ``deployment``: set because of where and how the library is run. The
#:   credentials, addresses, ports and paths, the host's capacity and
#:   decoder, the security posture, and the choices about what is served that
#:   have more than one right answer (the codec pin, the publish path, the
#:   audio, the LAN-only connect). It stays for as long as the thing it
#:   describes does.
#: * ``tuning``: a number sized by measurement: a timeout, a grace, a retry
#:   limit, a buffer, an audio level. It goes with the behaviour it sizes.
#: * ``escape hatch``: turns a fix or a default-on behaviour off, or restores
#:   one the library has moved on from. The library has one answer and the
#:   knob is there in case that answer misbehaves, so it is on a clock: see
#:   :func:`review_at`.
#: * ``experiment``: turns on something that is off by default and still under
#:   evaluation. It ends by becoming the default (its switch is then an escape
#:   hatch) or by being removed.
DEPLOYMENT = "deployment"
TUNING = "tuning"
ESCAPE_HATCH = "escape hatch"
EXPERIMENT = "experiment"
TIERS = (DEPLOYMENT, TUNING, ESCAPE_HATCH, EXPERIMENT)

#: An escape hatch is reviewed once it is this many minor versions old: one
#: that first shipped in any 1.5.x release is due when the version reaches
#: 1.7.0. Two, so that a hatch has always been through the whole of one minor
#: line after the one it shipped in before anybody has to decide, and so that
#: a patch release never trips the rule. Why not one or three is in
#: docs/RELEASING.md.
REVIEW_AFTER_MINORS = 2

#: Releases before 1.0.0 (0.x, then the 1.0.0 betas and release candidates)
#: were all pre-releases of the first stable one, so a hatch that shipped in
#: any of them is counted from 1.0.
_FIRST_STABLE_MINOR = (1, 0)

_VERSION = re.compile(r"(\d+)\.(\d+)")


def minor_of(version: str) -> "tuple[int, int]":
    """``(major, minor)`` of a version string: ``"1.5.13"`` and ``"1.5"`` are
    ``(1, 5)``, ``"1.0.0rc19"`` is ``(1, 0)``. Anything else raises."""
    m = _VERSION.match(version)
    if m is None:
        raise ValueError(f"not a version: {version!r}")
    return (int(m.group(1)), int(m.group(2)))


@dataclass(frozen=True)
class Keep:
    """Why an escape hatch is still here past its review point.

    ``reason`` is why it was kept, in a sentence somebody can check later;
    ``review`` is the minor version (``"1.7"``) to look again at, when the
    suite asks once more."""

    reason: str
    review: str


@dataclass(frozen=True)
class Knob:
    """One environment variable.

    ``kind`` picks the parser; ``default`` is what an unset, unparseable or
    non-finite value reads as; ``minimum`` (numeric kinds only) is a floor the
    value is clamped to, for knobs where a negative would be a bug rather than
    a setting. ``note`` records anything a reader of the table should know
    that the kind does not say, including where a call site still parses the
    raw value itself.
    """

    name: str
    default: Any
    kind: str
    minimum: Optional[float] = None
    #: A value below this reads as the default (not clamped): for knobs whose
    #: shipped rule is "a negative is a mistake, keep the default".
    reject_below: Optional[float] = None
    note: str = ""
    #: A credential (or the path to one). Its value never appears in a log
    #: line from this module or in :func:`snapshot`.
    secret: bool = False
    #: Set on a knob that is accepted and ignored: what replaced it, for the
    #: one warning :func:`warn_deprecated_once` logs when it is set.
    deprecated: Optional[str] = None
    #: One of :data:`TIERS`. Every registered knob has one; ``None`` is only
    #: for a knob built outside the registry (a call site's own default).
    tier: Optional[str] = None
    #: The release the knob first shipped in, as tagged (``"1.0.0rc19"``).
    #: Required on an escape hatch, where it starts the review clock. From
    #: ``git log -S<NAME> --reverse`` and the first tag holding that commit;
    #: ``"0.10.0"`` is the oldest tag there is, so it reads "0.10.0 or before".
    since: Optional[str] = None
    #: On an escape hatch kept past its review point: why, and until when.
    keep: Optional[Keep] = None


REDACTED = "<redacted>"


def _rejected(knob: Knob, raw: str, why: str) -> None:
    shown = REDACTED if knob.secret else repr(raw)
    _LOGGER.debug("%s=%s %s; using %r", knob.name, shown, why, knob.default)


def _parse_float(raw: str, knob: Knob) -> float:
    try:
        v = float(raw)
    except (TypeError, ValueError):
        _rejected(knob, raw, "is not a number")
        return float(knob.default)
    if not math.isfinite(v):
        _rejected(knob, raw, "is not finite")
        return float(knob.default)
    if knob.reject_below is not None and v < knob.reject_below:
        _rejected(knob, raw, f"is below {knob.reject_below:g}")
        return float(knob.default)
    if knob.minimum is not None and v < knob.minimum:
        return float(knob.minimum)
    return v


def _parse_int(raw: str, knob: Knob) -> int:
    try:
        v = int(raw)
    except (TypeError, ValueError):
        _rejected(knob, raw, "is not an integer")
        return int(knob.default)
    if knob.reject_below is not None and v < knob.reject_below:
        _rejected(knob, raw, f"is below {knob.reject_below:g}")
        return int(knob.default)
    if knob.minimum is not None and v < knob.minimum:
        return int(knob.minimum)
    return v


def read_knob(knob: Knob, env: Optional[Mapping[str, str]] = None) -> Any:
    """The value of ``knob`` from ``env`` (default ``os.environ``)."""
    _env = os.environ if env is None else env
    raw = _env.get(knob.name)
    if raw is None:
        return knob.default
    kind = knob.kind
    if kind == "float":
        return _parse_float(raw, knob)
    if kind == "int":
        return _parse_int(raw, knob)
    if kind == "bool_on":
        return raw.strip().lower() not in _FALSY
    if kind == "bool_on_blank_off":
        return raw.strip().lower() not in (*_FALSY, "")
    if kind == "bool_off":
        return raw.strip().lower() in _TRUTHY
    if kind == "bool_zero":
        return raw != "0"
    if kind == "bool_one":
        return raw == "1"
    if kind == "bool_nonempty":
        return bool(raw)
    if kind == "list":
        return [u.strip() for u in raw.split(",") if u.strip()]
    if kind == "str":
        return raw
    raise ValueError(f"unknown knob kind {kind!r} for {knob.name}")


def read(
    name: str,
    env: Optional[Mapping[str, str]] = None,
    overrides: "Optional[StreamSettings]" = None,
) -> Any:
    """The value of the registered knob ``name``. Unknown names raise
    ``KeyError``: an unregistered read is a programming error, not a default.

    ``overrides`` is the camera's :class:`StreamSettings`, for the knobs it
    carries. The one precedence rule: a value set there, then the environment
    variable if it is set, then the default. ``None`` is today's read."""
    knob = KNOBS[name]
    if overrides is not None:
        if not isinstance(overrides, StreamSettings):
            raise TypeError(
                f"overrides must be StreamSettings, not {type(overrides).__name__}"
            )
        value = overrides.get(name)
        if value is not None:
            return value
    return read_knob(knob, env)


def read_or_none(name: str, env: Optional[Mapping[str, str]] = None) -> Any:
    """Like :func:`read`, but ``None`` when the variable is unset, for the
    call sites whose "unset" means something no value can (a default that
    depends on the camera, or on what has been observed)."""
    _env = os.environ if env is None else env
    if _env.get(name) is None:
        return None
    return read_knob(KNOBS[name], _env)


def tristate(name: str, env: Optional[Mapping[str, str]] = None) -> Optional[bool]:
    """A registered boolean knob as True, False or None ("no opinion").

    A recognised truthy token is True and a recognised falsy one is False;
    unset, blank or anything else is None. For a caller that must defer to
    the default wherever it lives rather than apply one (the CLI's per-camera
    options; see ``__main__._env_bool``). Unknown names raise ``KeyError``."""
    knob = KNOBS[name]
    if knob.kind not in BOOL_KINDS:
        raise ValueError(f"{name} is not a boolean knob")
    _env = os.environ if env is None else env
    val = (_env.get(name) or "").strip().lower()
    if val in _TRUTHY:
        return True
    if val in _FALSY:
        return False
    return None


def snapshot(env: Optional[Mapping[str, str]] = None) -> "dict[str, Any]":
    """The effective value of every knob that is set, for a diagnostic dump.

    Unset knobs are left out (their value is the documented default). A secret
    knob that is set reads as ``"<redacted>"``, never as its value."""
    _env = os.environ if env is None else env
    out: "dict[str, Any]" = {}
    for name, knob in KNOBS.items():
        if _env.get(name) is None:
            continue
        out[name] = REDACTED if knob.secret else read_knob(knob, _env)
    return out


def default(name: str) -> Any:
    return KNOBS[name].default


def is_set(name: str, env: Optional[Mapping[str, str]] = None) -> bool:
    """Whether ``name`` is set to a non-empty value, whatever it parses as."""
    _env = os.environ if env is None else env
    return bool(_env.get(name))


def review_at(knob: Knob) -> "Optional[tuple[int, int]]":
    """The ``(major, minor)`` at which ``knob`` is due for review, or None
    when the rule does not apply to it.

    The rule applies to an escape hatch that is still live. A deprecated one
    has already been retired (it is accepted and ignored, and goes in the next
    major), and the other tiers leave some other way. Without a :class:`Keep`
    the review point is :data:`REVIEW_AFTER_MINORS` minor versions after the
    one it shipped in, counted from 1.0 for anything older; with one it is the
    version the ``Keep`` names."""
    if knob.tier != ESCAPE_HATCH or knob.deprecated:
        return None
    if knob.keep is not None:
        return minor_of(knob.keep.review)
    if knob.since is None:
        raise ValueError(
            f"{knob.name}: an escape hatch needs the version it shipped in"
        )
    major, minor = max(minor_of(knob.since), _FIRST_STABLE_MINOR)
    return (major, minor + REVIEW_AFTER_MINORS)


def due_for_review(
    version: str, knobs: "Optional[Mapping[str, Knob]]" = None
) -> "list[Knob]":
    """The escape hatches whose review point ``version`` has reached, in
    registry order. Only the major and minor of ``version`` count, so a patch
    release never adds to the list."""
    now = minor_of(version)
    out = []
    for knob in (KNOBS if knobs is None else knobs).values():
        at = review_at(knob)
        if at is not None and now >= at:
            out.append(knob)
    return out


def _registry(*knobs: Knob) -> "dict[str, Knob]":
    out: "dict[str, Knob]" = {}
    for k in knobs:
        if k.name in out:
            raise ValueError(f"duplicate knob {k.name}")
        out[k.name] = k
    return out


# What replaced the knobs that are accepted and ignored, shared by a group.
_SDES_GRACE_REPLACEMENT = (
    "the SDES open abandons a first-media wait on one timer,"
    " AIDOT_SDES_NO_MEDIA_GRACE_S (no media that long after the answer)"
)
_DTLS_SLOW_PROBE_REPLACEMENT = (
    "the DTLS serve loop retries a failed open on one backoff from 15 s up to 600 s"
)


def _retire_in_1_6(what: str, instead: str) -> Keep:
    """The ``Keep`` of an escape hatch that was past its review point when the
    review rule arrived and has been ruled on since: it goes in 1.6.0.

    ``what`` says what the knob restores and what is known of its use;
    ``instead`` is what somebody who set it is left with, and becomes its
    ``deprecated=`` then. It is kept until 1.6.0 because taking a setting away
    belongs in a minor release: the review stays at 1.6, so the suite fails on
    the commit that moves the version there until this is carried out."""
    return Keep(
        reason=(
            f"{what}. Decided 2026-12-22: deprecate it in 1.6.0 ({instead})."
            " Kept until then because taking a setting away belongs in a minor"
            " release, not a patch"
        ),
        review="1.6",
    )


#: The inventory. Grouped as docs/ENVIRONMENT.md groups them; the README's
#: user-facing table is the first group. Defaults match the call sites they
#: replaced, measured or not. Every read goes through this module.
KNOBS: "dict[str, Knob]" = _registry(
    # --- credentials and the account (README) ------------------------------
    Knob("AIDOT_USERNAME", None, "str", secret=True, tier=DEPLOYMENT),
    Knob("AIDOT_PASSWORD", None, "str", secret=True, tier=DEPLOYMENT),
    Knob(
        "AIDOT_COUNTRY",
        "US",
        "str",
        note="read per login; an empty value is passed through as empty",
        tier=DEPLOYMENT,
    ),
    Knob(
        "AIDOT_TOKEN_FILE",
        None,
        "str",
        secret=True,
        note="the CLI's token cache",
        tier=DEPLOYMENT,
    ),
    Knob(
        "AIDOT_CRED_KEY_FILE",
        None,
        "str",
        secret=True,
        note="Fernet key path",
        tier=DEPLOYMENT,
    ),
    Knob(
        "AIDOT_INCLUDE_SHARED_HOUSES",
        False,
        "bool_off",
        note="1/true/yes/on enables; was bool_zero, where false meant on",
        tier=DEPLOYMENT,
    ),
    # --- camera streaming / tuning (README) ---------------------------------
    Knob(
        "AIDOT_VIDEO_DECODER",
        None,
        "str",
        note="a decoder name or hwaccel:<method>",
        tier=DEPLOYMENT,
    ),
    Knob("AIDOT_DISABLE_HWACCEL", False, "bool_off", tier=DEPLOYMENT),
    Knob("AIDOT_MAX_CONCURRENT_STREAMS", 3, "int", minimum=1, tier=DEPLOYMENT),
    Knob("AIDOT_MAX_CONCURRENT_OPENS", 2, "int", minimum=1, tier=DEPLOYMENT),
    Knob(
        "AIDOT_SDES_CONNECTION_MODE",
        None,
        "str",
        note="auto | lan | relay; anything else is auto",
        tier=DEPLOYMENT,
    ),
    Knob(
        "AIDOT_SDES_VIDEO_PT",
        "96",
        "str",
        note="sdes_open.py parses 96 | 97 | none",
        tier=DEPLOYMENT,
    ),
    Knob(
        "AIDOT_PERSISTENT_MQTT",
        None,
        "str",
        deprecated="every MQTT operation uses the one persistent connection",
        tier=ESCAPE_HATCH,
        since="0.10.0",
    ),
    Knob("AIDOT_DIRECT_PUBLISH", True, "bool_on", tier=DEPLOYMENT),
    Knob("AIDOT_PUBLISH_AAC", True, "bool_on", tier=DEPLOYMENT),
    Knob("AIDOT_HLS_DIRECT_TS", True, "bool_on", tier=DEPLOYMENT),
    Knob("AIDOT_LOGIN_RETRY_LIMIT", 6, "int", tier=TUNING),
    # --- security hardening (README) ----------------------------------------
    Knob("AIDOT_ALLOW_LAN_SERVE", False, "bool_off", tier=DEPLOYMENT),
    Knob("AIDOT_DTLS_PINNED_FP", None, "str", tier=DEPLOYMENT),
    Knob(
        "AIDOT_DTLS_PIN_LEARN",
        True,
        "bool_on",
        note="learn and pin each DTLS camera's certificate (camera/dtls_pins.py)",
        tier=ESCAPE_HATCH,
        since="1.5.0",
    ),
    Knob(
        "AIDOT_ALLOW_PLAINTEXT_MQTT",
        False,
        "bool_off",
        note="accept a non-TLS MQTT broker URL from the cloud",
        tier=DEPLOYMENT,
    ),
    Knob(
        "AIDOT_EXTRA_REGIONS",
        [],
        "list",
        note="regions accepted beyond us, eu, jp; each must be a hostname label",
        tier=DEPLOYMENT,
    ),
    Knob(
        "AIDOT_SDES_HOLEPUNCH_HOST",
        None,
        "str",
        note='"" disables the vendor fallback',
        tier=DEPLOYMENT,
    ),
    # --- streaming knobs (ENVIRONMENT.md) -----------------------------------
    Knob(
        "AIDOT_FAST_CONNECT",
        False,
        "bool_off",
        note="DTLS only; per-camera option wins; the CLI also reads it as a tri-state (__main__.py)",
        tier=DEPLOYMENT,
    ),
    Knob("AIDOT_FAST_CONNECT_HOST_ONLY", False, "bool_one", tier=DEPLOYMENT),
    Knob(
        "AIDOT_SDES_FAST_LIVEPLAY",
        True,
        "bool_on",
        tier=ESCAPE_HATCH,
        since="0.10.0",
        keep=_retire_in_1_6(
            "0 restores the blocking livePlayResp wait, about 4.5 s of a cold"
            " start. On by default since 0.7.32. The Home Assistant"
            " integration keeps the same choice as an option of its own, for"
            " a camera whose live view drops to a snapshot, and passes it per"
            " camera, so it does not read this variable; nothing recorded"
            " shows the variable itself was needed",
            instead=(
                "the choice stays per camera, which is how the integration"
                " makes it; only the process-wide variable goes"
            ),
        ),
    ),
    Knob(
        "AIDOT_DTLS_FAST_LIVEPLAY",
        True,
        "bool_on",
        tier=ESCAPE_HATCH,
        since="0.10.0",
        keep=_retire_in_1_6(
            "0 restores the livePlayReq-echo and livePlayResp waits, about 2 s"
            " of a cold LAN open. On by default since it shipped, and nothing"
            " recorded shows 0 was ever needed",
            instead="the waits go with it; nothing replaces them",
        ),
    ),
    Knob(
        "AIDOT_SDES_LIVEPLAY_ECHO_S",
        0.25,
        "float",
        reject_below=0.0,
        note="unset: 0.25 on either liveplay path",
        tier=TUNING,
    ),
    Knob("AIDOT_ABANDONED_MEDIA_GRACE_S", 8.0, "float", reject_below=0.0, tier=TUNING),
    Knob("AIDOT_BATTERY_STALE_OFFER_GRACE_S", 15.0, "float", tier=TUNING),
    Knob("AIDOT_SDES_NO_MEDIA_GRACE_S", 20.0, "float", tier=TUNING),
    Knob(
        "AIDOT_SDES_NO_PROBE_GRACE_S",
        0.0,
        "float",
        note=(
            "abandon a no-probe stall (the camera answered but its ICE agent"
            " sent no STUN probe, so nothing nominates) this many seconds after"
            " the answer, instead of the full no-media grace. Opt-in: unset is"
            " the no-media grace whatever that is set to (sdes_open reads it"
            " with read_or_none), so it only acts when set lower; 0, or a value"
            " that does not parse, is off. A no-probe"
            " stall never recovers, so a weak-link camera that stalls this way"
            " often cycles to a fresh offer faster, inside its ~29 s wake window"
        ),
        tier=TUNING,
    ),
    Knob(
        "AIDOT_SDES_ECHO_WAIT_S",
        None,
        "str",
        deprecated="the SDES open no longer waits for a webrtcReq echo",
        tier=TUNING,
    ),
    *(
        Knob(_name, None, "str", deprecated=_SDES_GRACE_REPLACEMENT, tier=TUNING)
        for _name in (
            "AIDOT_SDES_UNREACHABLE_NOMINEE_GRACE_S",
            "AIDOT_SDES_ANSWER_PROBE_GRACE_S",
            "AIDOT_SDES_TRIGGER_GRACE_S",
        )
    ),
    Knob("AIDOT_PINNED_CODEC_RETRIES", 2, "int", reject_below=0, tier=TUNING),
    Knob(
        "AIDOT_SDES_SERVE_AUDIO",
        True,
        "bool_on",
        note="the CLI also reads it as a tri-state (__main__.py)",
        tier=DEPLOYMENT,
    ),
    Knob(
        "AIDOT_SDES_NACK",
        True,
        "bool_on_blank_off",
        note="an empty value turns it off",
        tier=ESCAPE_HATCH,
        since="1.0.0b23",
        keep=Keep(
            reason=(
                "0, or an empty value, stops the retransmission requests."
                " Nothing recorded shows off was ever needed, and nobody sets"
                " it. Kept (decided 2026-12-22) as the one way to tell on an"
                " installed release whether the requests have a part in a"
                " camera's loss: one battery A001513 on the fleet loses"
                " packets for a reason not yet found. Deprecate it once that"
                " is explained, or at 1.7 if the switch has still not been"
                " used to answer it"
            ),
            review="1.7",
        ),
    ),
    Knob("AIDOT_SDES_DEDUP", True, "bool_on", tier=ESCAPE_HATCH, since="1.5.8"),
    Knob("AIDOT_SDES_TALK_FILL", True, "bool_on", tier=ESCAPE_HATCH, since="1.5.13"),
    Knob("AIDOT_HLS_TS_PORT", 0, "int", minimum=0, tier=DEPLOYMENT),
    Knob("AIDOT_PUBLISH_GAP_WARN_S", 1.0, "float", minimum=0.0, tier=TUNING),
    Knob(
        "AIDOT_SERVE_RELAY",
        True,
        "bool_zero",
        tier=ESCAPE_HATCH,
        since="0.10.0",
        keep=Keep(
            reason=(
                "In use: the Home Assistant integration sets it to 0 as it"
                " loads, because the relay's accept loop was seen dead under"
                " Home Assistant 2026.7. Retire it with the relay itself, or"
                " once the integration no longer sets it"
            ),
            review="1.7",
        ),
    ),
    Knob("AIDOT_DTLS_VIDEO_GRACE_S", 30.0, "float", tier=TUNING),
    Knob("AIDOT_DTLS_SERVE_OPEN_TIMEOUT_S", 75.0, "float", tier=TUNING),
    Knob("AIDOT_DTLS_SERVE_ICE_WAIT_S", 30.0, "float", tier=TUNING),
    Knob("AIDOT_DTLS_FUTILE_VIDEO_LIMIT", 5, "int", tier=TUNING),
    Knob("AIDOT_LOGIN_RETRY_CAP_S", 60.0, "float", tier=TUNING),
    Knob("AIDOT_LOGIN_CONNECT_TIMEOUT_S", 20.0, "float", tier=TUNING),
    Knob("AIDOT_LAN_STABLE_SESSION_S", 60.0, "float", minimum=0.0, tier=TUNING),
    # --- deeper internals (ENVIRONMENT.md) ----------------------------------
    Knob("AIDOT_STREAM_IDLE_S", 120.0, "float", tier=TUNING),
    Knob("AIDOT_BATTERY_UNKNOWN_VIEWER_RELEASE_S", 300.0, "float", tier=TUNING),
    Knob("AIDOT_STREAM_STARTUP_GRACE_S", 60.0, "float", tier=TUNING),
    Knob("AIDOT_ICE_DISCONNECT_S", 8.0, "float", tier=TUNING),
    Knob("AIDOT_DTLS_RETRY_GATE_S", 15.0, "float", tier=TUNING),
    Knob("AIDOT_BUSY_RETRY_S", 45.0, "float", tier=TUNING),
    Knob("AIDOT_DTLS_SHORT_SESSION_S", 30.0, "float", minimum=0.0, tier=TUNING),
    Knob("AIDOT_BUSY_BACKOFF_S", 20.0, "float", tier=TUNING),
    Knob("AIDOT_OFFLINE_RECHECK_S", 30.0, "float", tier=TUNING),
    Knob("AIDOT_OFFLINE_PROBE_S", 600.0, "float", tier=TUNING),
    Knob("AIDOT_FUTILE_KEEPALIVE_LIMIT", 5, "int", tier=TUNING),
    *(
        Knob(_name, None, "str", deprecated=_DTLS_SLOW_PROBE_REPLACEMENT, tier=TUNING)
        for _name in (
            "AIDOT_DTLS_SLOW_PROBE_THRESHOLD",
            "AIDOT_DTLS_SLOW_PROBE_INTERVAL_S",
            "AIDOT_DTLS_SLOW_PROBE_LOG_EVERY",
        )
    ),
    # Floored: at 0 or below the slow-probe wait slept 0 s per step and spun.
    Knob("AIDOT_DTLS_SLOW_PROBE_CHUNK_S", 5.0, "float", minimum=0.1, tier=TUNING),
    # A tuning value while the request it times was on by default; an escape
    # hatch since the default went to 0, which is when its clock starts.
    Knob(
        "AIDOT_GOP_PLI_S",
        0.0,
        "float",
        tier=ESCAPE_HATCH,
        since="0.10.0",
        keep=Keep(
            reason=(
                "A tuning value until 1.5.6, when its default went from 2 to"
                " 0. An escape hatch (2 restores the periodic keyframe"
                " request) only since then, so it is reviewed as one that"
                " shipped in 1.5"
            ),
            review="1.7",
        ),
    ),
    Knob(
        "AIDOT_STALL_PLI_S",
        0.0,
        "float",
        tier=ESCAPE_HATCH,
        since="0.10.0",
        keep=Keep(
            reason=(
                "A tuning value until 1.5.7, when its default went from 1.0"
                " to 0. An escape hatch (1.0 restores the keyframe request"
                " after a stall) only since then, so it is reviewed as one"
                " that shipped in 1.5"
            ),
            review="1.7",
        ),
    ),
    Knob("AIDOT_DTLS_LOSS_PLI", False, "bool_off", tier=ESCAPE_HATCH, since="1.5.7"),
    # Off on live SDES sessions since 1.5.9; SD playback keeps the old
    # schedule (0,1.5,2,3 then 30 s) unless these are set (sdes_open).
    Knob(
        "AIDOT_SDES_PLI_GAPS",
        [],
        "list",
        note="each entry a float; was 0,1.5,2,3 before 1.5.9",
        tier=ESCAPE_HATCH,
        since="0.10.0",
        keep=Keep(
            reason=(
                "A tuning value until 1.5.9, when its default went from"
                " 0,1.5,2,3 to empty. An escape hatch (the old list restores"
                " the start-up burst) only since then, so it is reviewed with"
                " AIDOT_SDES_PLI_S and AIDOT_SDES_STALL_PLI, which shipped in"
                " 1.5.9. SD playback reads it too"
            ),
            review="1.7",
        ),
    ),
    Knob(
        "AIDOT_SDES_PLI_S",
        0.0,
        "float",
        minimum=0.0,
        note="was 30 before 1.5.9",
        tier=ESCAPE_HATCH,
        since="1.5.9",
    ),
    Knob(
        "AIDOT_SDES_STALL_PLI",
        False,
        "bool_off",
        note="was on before 1.5.9",
        tier=ESCAPE_HATCH,
        since="1.5.9",
    ),
    Knob("AIDOT_SDES_LOSS_PLI", False, "bool_off", tier=EXPERIMENT),
    Knob("AIDOT_PUBLISH_DROP_DAMAGED", False, "bool_off", tier=EXPERIMENT),
    Knob(
        "AIDOT_SDES_STALL_NUDGE",
        True,
        "bool_zero",
        tier=ESCAPE_HATCH,
        since="1.0.0b32",
        keep=_retire_in_1_6(
            "0 stops the mid-session LIVING nudge. Nothing recorded shows off"
            " was ever needed",
            instead=(
                "AIDOT_SDES_STALL_NUDGE_AFTER_S stays, and a large value puts"
                " the nudge out of reach"
            ),
        ),
    ),
    Knob("AIDOT_SDES_STALL_NUDGE_AFTER_S", 2.5, "float", tier=TUNING),
    Knob("AIDOT_SDES_AUDIO_GAIN_DB", -8.0, "float", tier=TUNING),
    Knob("AIDOT_AUDIO_TARGET_DBFS", -15.0, "float", tier=TUNING),
    Knob("AIDOT_AUDIO_MAXGAIN_DB", 30.0, "float", tier=TUNING),
    Knob("AIDOT_AUDIO_MINGAIN_DB", -12.0, "float", tier=TUNING),
    Knob("AIDOT_AUDIO_GATE_DBFS", -45.0, "float", tier=TUNING),
    Knob(
        "AIDOT_SPROP_DIR",
        None,
        "str",
        note="the library's state directory",
        tier=DEPLOYMENT,
    ),
    Knob("AIDOT_REMB_TARGET_BPS", 0, "int", tier=EXPERIMENT),
    Knob(
        "AIDOT_HEALTH_LINE_S",
        60.0,
        "float",
        minimum=0.0,
        note="0 disables",
        tier=TUNING,
    ),
    Knob(
        "AIDOT_MQTT_CONFIG2",
        False,
        "bool_off",
        note="experimental; MQTT credentials from /v25/commons/mqttConfig2",
        tier=EXPERIMENT,
    ),
    # --- the ffmpeg serve and the recordings (ENVIRONMENT.md) ---------------
    Knob("AIDOT_SERVE_REORDER_QUEUE", 500, "int", tier=TUNING),
    Knob(
        "AIDOT_SERVE_MAX_DELAY_US",
        500000,
        "int",
        note="also the SDES publisher's reorder budget",
        tier=TUNING,
    ),
    Knob(
        "AIDOT_SERVE_INPUT_TIMEOUT_S",
        None,
        "str",
        note="client.py parses; unset means 30 s mains / 10 s battery",
        tier=TUNING,
    ),
    Knob(
        "AIDOT_SERVE_ARRIVAL_TS",
        True,
        "bool_on",
        tier=ESCAPE_HATCH,
        since="1.0.0rc19",
        keep=_retire_in_1_6(
            "0 has the ffmpeg serve trust the camera's RTP clock again."
            " Nothing recorded shows 0 was ever needed",
            instead="the serve stamps by arrival; nothing replaces the old stamps",
        ),
    ),
    Knob(
        "AIDOT_REORDER_SLACK_TICKS",
        180000,
        "int",
        note="negative reads as the default",
        tier=TUNING,
    ),
    Knob("AIDOT_FFMPEG", "ffmpeg", "str", tier=DEPLOYMENT),
    # --- endpoints and test seams (ENVIRONMENT.md) --------------------------
    Knob("AIDOT_API_BASE_TEMPLATE", None, "str", tier=DEPLOYMENT),
    Knob("AIDOT_SMARTHOME_URL_TEMPLATE", None, "str", tier=DEPLOYMENT),
    Knob("AIDOT_MQTT_URL", None, "str", tier=DEPLOYMENT),
    Knob(
        "AIDOT_STUN_SERVERS", ["stun:stun.l.google.com:19302"], "list", tier=DEPLOYMENT
    ),
    Knob(
        "AIDOT_TURN_SERVERS",
        ["stun:3.230.182.123:3478", "turn:3.230.182.123:5349"],
        "list",
        tier=DEPLOYMENT,
    ),
)


_DEPRECATED: "tuple[Knob, ...]" = tuple(k for k in KNOBS.values() if k.deprecated)
_deprecated_warned: "set[str]" = set()


def warn_deprecated_once(env: Optional[Mapping[str, str]] = None) -> None:
    """Log a WARNING for each deprecated knob that is set, once per knob per
    process. The knob does nothing; the line says what replaced it."""
    for knob in _DEPRECATED:
        if knob.name in _deprecated_warned or not is_set(knob.name, env):
            continue
        _deprecated_warned.add(knob.name)
        _LOGGER.warning(
            "%s is deprecated and ignored: %s. Unset it.", knob.name, knob.deprecated
        )


#: The knobs an account client can be given explicitly, by field. Each must be
#: a registered knob; the env var stays the fallback when a field is unset.
_STREAM_FIELDS: "dict[str, str]" = {
    "direct_publish": "AIDOT_DIRECT_PUBLISH",
    "publish_aac": "AIDOT_PUBLISH_AAC",
    "hls_direct_ts": "AIDOT_HLS_DIRECT_TS",
    "sdes_video_pt": "AIDOT_SDES_VIDEO_PT",
}
for _field, _name in _STREAM_FIELDS.items():
    if _name not in KNOBS:  # pragma: no cover - caught by the import itself
        raise ValueError(f"StreamSettings.{_field}: {_name} is not a registered knob")
_VIDEO_PT_VALUES = {"96": "96", "97": "97", "none": "none", "off": "none", "0": "none"}


@dataclass(frozen=True)
class StreamSettings:
    """Stream settings for one account client and every camera it creates.

    Pass one as ``CameraClient(..., stream_settings=...)``. Each field is one
    ``AIDOT_*`` variable; ``None`` (the default) has no opinion, so the
    variable is read as before, and an empty ``StreamSettings()`` behaves
    exactly like none at all. A field that is set wins over the variable for
    this client's cameras only: two clients in one process do not see each
    other's settings.

    ``sdes_video_pt`` takes ``96`` (pin H.264), ``97`` (pin H.265) or
    ``"none"`` (leave the camera its choice), as an int or a string.
    """

    direct_publish: Optional[bool] = None  # AIDOT_DIRECT_PUBLISH
    publish_aac: Optional[bool] = None  # AIDOT_PUBLISH_AAC
    hls_direct_ts: Optional[bool] = None  # AIDOT_HLS_DIRECT_TS
    sdes_video_pt: "Optional[int | str]" = None  # AIDOT_SDES_VIDEO_PT

    def __post_init__(self) -> None:
        for field in ("direct_publish", "publish_aac", "hls_direct_ts"):
            value = getattr(self, field)
            if value is not None and not isinstance(value, bool):
                raise TypeError(f"StreamSettings.{field} must be a bool or None")
        pt = self.sdes_video_pt
        if pt is not None:
            norm = _VIDEO_PT_VALUES.get(str(pt).strip().lower())
            if norm is None or isinstance(pt, bool):
                raise ValueError(
                    f"StreamSettings.sdes_video_pt must be 96, 97 or 'none', not {pt!r}"
                )
            object.__setattr__(self, "sdes_video_pt", norm)

    def get(self, name: str) -> Any:
        """The value set for the knob ``name``, or None when it is not set."""
        for field, knob in _STREAM_FIELDS.items():
            if knob == name:
                return getattr(self, field)
        return None

    def as_env(self) -> "dict[str, Any]":
        """The fields that are set, by variable name (for a diagnostic)."""
        return {
            knob: getattr(self, field)
            for field, knob in _STREAM_FIELDS.items()
            if getattr(self, field) is not None
        }


def stream_settings_of(obj: Any) -> "Optional[StreamSettings]":
    """``obj.stream_settings`` when it is a :class:`StreamSettings`, else None.

    How a camera's read sites find their client's settings: an object without
    them (a test double, a client built before this existed) reads as before."""
    value = getattr(obj, "stream_settings", None)
    return value if isinstance(value, StreamSettings) else None
