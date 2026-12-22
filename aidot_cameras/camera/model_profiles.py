"""Per-model handling, in one table.

Every decision the library takes from a camera's model id (``LK.IPC.*``) is a
field of :class:`ModelProfile`, every model family the library knows is a row
of :data:`MODEL_PROFILES`, and :func:`resolve_model_profile` is the one place
an id is matched to a row. Nothing else in the package compares a model id:
``tests/test_model_profiles.py`` walks the source for a model id spelled
outside this module.

A field exists only because some code reads it. What is NOT decided here:

- the transport. DTLS or SDES is the cloud's ``enableSdes`` property
  (``is_sdes_camera``), whatever the model;
- battery power when the camera's own cloud data shows a battery. That
  evidence leads (``_battery_evidence``); ``battery`` below is what is left
  when there is none;
- whether a device is a camera at all (``aidot_cameras.const.is_camera_model``).

This is not the cloud's profile of a model, the properties it declares
(``CameraDeviceInformation.declared_properties``): that is data the cloud
sends, and this is what the library has learned about the hardware.

The human-readable table, with what was measured on each model, is in
``docs/CAMERAS.md`` ("Supported cameras").
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional


@dataclass(frozen=True)
class ModelProfile:
    """What the library does differently for one model family.

    The defaults are the generic handling, so a row names only what differs.
    """

    #: The token that selects the row: it is looked for anywhere in the model
    #: id, so a firmware/hardware revision suffix (``LK.IPC.A001513-1``, the
    #: way ``A000088-1`` exists) gets its base model's row. Empty on the
    #: generic profile, which no id selects.
    family: str

    #: When set, the row is for this whole model id only, and it is tried
    #: before the family rows. Two A001064 rules have always been matched this
    #: way; see the A001064 rows.
    exact_id: Optional[str] = None

    #: A battery / low-power model: ``is_battery_camera`` when the camera's
    #: cloud data carries no battery evidence, and through it every battery
    #: guard and the ``powerType`` of livePlayReq / webrtcReq (2 battery,
    #: 1 wired; IpcServiceImpl.java B()). One answer for the guards and the
    #: wire, so they cannot drift apart.
    battery: bool = False

    #: The camera sends TUTK-framed media instead of standard SRTP (confirmed
    #: 2026-05-02): it announces an ASCII-printable fake SDES key and sends
    #: packets with a TUTK SFrame header (0xC8 audio / 0xC9 video) and an SSRC
    #: that differs from the one in the SDP. For these the ffmpeg SDP is plain
    #: RTP/AVP (no SRTP decryption attempt) and the bridge strips the TUTK
    #: header before forwarding. The bridge is the SDES path's only decryptor,
    #: so the SDES open refuses a model without this, and only a model with it
    #: can feed the in-sync TS.
    plain_rtp: bool = False

    #: Put an SCTP data channel in the DTLS offer. Most KVS-WebRTC firmware
    #: (A000088, A001513) sends SCTP control messages over DTLS
    #: application_data after the handshake; with no SCTP transport on our
    #: side the camera retransmits, then tears DTLS down with close_notify
    #: after about 22 s (seen by byte-tap).
    offer_datachannel: bool = True

    #: May use SDES fast-liveplay (send webrtcReq without the livePlay waits).
    #: False is a correctness exclusion that no option or variable overrides.
    sdes_fast_liveplay: bool = True


#: One row per model family. A family not listed gets :data:`GENERIC_PROFILE`.
MODEL_PROFILES: tuple[ModelProfile, ...] = (
    # M3 Pro, incl. A000088-1. Nothing model-specific: it is a DTLS camera
    # because its cloud profile says so, and the generic handling fits it.
    ModelProfile(family="A000088"),
    # "L2" battery camera.
    ModelProfile(family="A001513", battery=True, plain_rtp=True),
    # PTZ, by its whole id. No data channel: across runs it answered a
    # datachannel offer with no m=application section, a different kind, or
    # extra video sections, each of which breaks setRemoteDescription. No
    # fast-liveplay: it must be armed BEFORE our webrtcReq, and sending that
    # about 4.5 s earlier cost it media in a live A/B (2/2 -> 1/2; the flag
    # was soak-validated only on the A001513).
    ModelProfile(
        family="A001064",
        exact_id="LK.IPC.A001064",
        plain_rtp=True,
        offer_datachannel=False,
        sdes_fast_liveplay=False,
    ),
    # PTZ under any other id, a revision suffix included: the TUTK framing
    # only. The two rules above were written against the whole id and the
    # framing against a substring, so a suffixed A001064 has never had them.
    # Kept as found: no such camera has been measured either way.
    ModelProfile(family="A001064", plain_rtp=True),
    # Battery cameras known from their cloud profile only; no unit measured.
    ModelProfile(family="A001108", battery=True),
    ModelProfile(family="A001360", battery=True),
)

#: The handling of a camera whose model id names no known family.
GENERIC_PROFILE = ModelProfile(family="")

_BY_EXACT_ID: dict[str, ModelProfile] = {
    p.exact_id: p for p in MODEL_PROFILES if p.exact_id is not None
}
_BY_FAMILY: tuple[ModelProfile, ...] = tuple(
    p for p in MODEL_PROFILES if p.exact_id is None
)


def _combined(rows: list[ModelProfile]) -> ModelProfile:
    """One profile for an id that names several families.

    No such camera exists. Each rule used to be asked of the id on its own
    ("does it name any model in this list"), so such an id got every named
    family's handling; this keeps that answer.
    """
    return ModelProfile(
        family="+".join(p.family for p in rows),
        battery=any(p.battery for p in rows),
        plain_rtp=any(p.plain_rtp for p in rows),
        offer_datachannel=all(p.offer_datachannel for p in rows),
        sdes_fast_liveplay=all(p.sdes_fast_liveplay for p in rows),
    )


def resolve_model_profile(model_id: Optional[str]) -> ModelProfile:
    """The profile for a model id; the generic one for an unknown or missing id.

    A whole-id row wins. Otherwise the id selects every family whose token it
    contains - by substring on purpose, and case-sensitively - which for a
    real id is one row or none.
    """
    if not model_id or not isinstance(model_id, str):
        return GENERIC_PROFILE
    exact = _BY_EXACT_ID.get(model_id)
    if exact is not None:
        return exact
    rows = [p for p in _BY_FAMILY if p.family in model_id]
    if not rows:
        return GENERIC_PROFILE
    if len(rows) == 1:
        return rows[0]
    return _combined(rows)


def model_profile_of(camera: Any) -> ModelProfile:
    """The profile of a camera client, from its ``info.model_id``.

    A client without ``info`` (a test double, or one not yet populated) gets
    the generic profile.
    """
    return resolve_model_profile(
        getattr(getattr(camera, "info", None), "model_id", None)
    )


def plain_rtp_families() -> tuple[str, ...]:
    """The families whose SDES media the bridge decrypts, sorted, for the
    refusal that tells a user which models the SDES open takes."""
    return tuple(sorted({p.family for p in MODEL_PROFILES if p.plain_rtp}))
