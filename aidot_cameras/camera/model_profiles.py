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

from dataclasses import dataclass, fields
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

    #: The camera acts on its power switch (``TurnOnOff``). False where the
    #: firmware takes the write, answers that all is well and does nothing: the
    #: A001513's setter is empty and its getter always says 1 (V3.01.03,
    #: ``lds_camera_set_privacy_mode``). There the switch is not offered and a
    #: reported value is not believed, as it would leave a camera "off" that
    #: goes on recording.
    power_switch: bool = True

    #: A stored speaker volume above 4, the last of the five steps every model
    #: has, plays at the loudest step; elsewhere at the middle one. Older
    #: versions of this library wrote 0-100 as it was.
    loudest_over_range: bool = False

    #: Night vision has a fourth mode, in colour under the white light. The
    #: others store the number and do nothing with it.
    color_night_vision: bool = False

    #: The quality command (SETSTREAMCTRL, 800) leaves an ordinary live view
    #: alone. False where it stops the picture: a camera without dynamic bitrate
    #: moves the viewer to its main stream on "hd", and that is H.265, for which
    #: an ordinary view (client class 2) has no video section (A001513 V3.01.03,
    #: read in the firmware, not tried).
    quality_on_sub_stream: bool = True

    #: The camera keeps a package detection setting. The A000088 answers with
    #: one, takes a change and stores it nowhere: its firmware has places for
    #: person, pet and vehicle only, and three of three read "off" again minutes
    #: after it was switched on (2026-12-27).
    package_detection: bool = True

    #: Detection zones are used only while ``publicZone`` is 1. The A001064 and
    #: A001513 never look at it: there a zone that is kept is used.
    detection_zone_switch: bool = False

    #: The camera records an event when told to (``startEventRecord``). The
    #: A001513 confirms the request and does nothing (V3.01.03, 0x46befc). Not
    #: the A000088: asked once, three of three went on reporting a "Sensor
    #: trigger alarm" every 60 s for ten hours (V1.05.09, V2.00.01, 2026-12-28).
    #: No request that ends it is known; a reboot does.
    record_now: bool = False

    #: Silence sent ahead of a talk's first word, in milliseconds, and once more
    #: before the speaker is closed. The A001064's player takes sound in blocks
    #: of 62.5 ms and sleeps 100 ms whenever its buffer runs empty inside one
    #: (V3.05.25), so sound that arrives just in time plays with breaks.
    talk_lead_ms: int = 0


#: One row per model family. A family not listed gets :data:`GENERIC_PROFILE`.
MODEL_PROFILES: tuple[ModelProfile, ...] = (
    # M3 Pro, incl. A000088-1. A DTLS camera because its cloud profile says so;
    # the generic handling fits its sessions.
    ModelProfile(
        family="A000088",
        package_detection=False,
        detection_zone_switch=True,
    ),
    # "L2" battery camera.
    ModelProfile(
        family="A001513",
        battery=True,
        plain_rtp=True,
        power_switch=False,
        loudest_over_range=True,
        quality_on_sub_stream=False,
    ),
    # PTZ. No data channel: across runs it answered a datachannel offer with
    # no m=application section, a different kind, or extra video sections,
    # each of which breaks setRemoteDescription. No fast-liveplay: it must be
    # armed BEFORE our webrtcReq, and sending that about 4.5 s earlier cost it
    # media in a live A/B (2/2 -> 1/2; the flag was soak-validated only on the
    # A001513). Both rules were once matched against the whole id
    # "LK.IPC.A001064" while the framing matched the family, so a revision
    # suffix would have had the framing and not the other two. No such camera
    # has been seen; a revision of this hardware is taken to behave as it
    # does, the way a revision of every other family gets its family's row.
    ModelProfile(
        family="A001064",
        plain_rtp=True,
        offer_datachannel=False,
        sdes_fast_liveplay=False,
        color_night_vision=True,
        record_now=True,
        talk_lead_ms=250,
    ),
    # Battery cameras known from their cloud profile only; no unit measured.
    ModelProfile(family="A001108", battery=True),
    ModelProfile(family="A001360", battery=True),
)

#: The handling of a camera whose model id names no known family.
GENERIC_PROFILE = ModelProfile(family="")


def _combined(rows: list[ModelProfile]) -> ModelProfile:
    """One profile for an id that names several families.

    No such camera exists. Each rule is asked of the id on its own ("does it
    name a family that has it"), so such an id gets every named family's
    handling.
    """
    # What a family has or lacks against the generic handling, the id has too.
    named = {
        field.name: next(
            (v for p in rows if (v := getattr(p, field.name)) != field.default),
            field.default,
        )
        for field in fields(ModelProfile)
        if field.name != "family"
    }
    return ModelProfile(family="+".join(p.family for p in rows), **named)


def resolve_model_profile(model_id: Optional[str]) -> ModelProfile:
    """The profile for a model id; the generic one for an unknown or missing id.

    The id selects every family whose token it contains - by substring on
    purpose, and case-sensitively - which for a real id is one row or none.
    """
    if not model_id or not isinstance(model_id, str):
        return GENERIC_PROFILE
    rows = [p for p in MODEL_PROFILES if p.family in model_id]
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
