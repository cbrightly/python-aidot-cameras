"""Camera data models, split out of client.py (behavior-preserving).

CameraStatusData / CameraDeviceInformation extend the core DeviceStatusData /
DeviceInformation; VideoFrame is the decoded-frame container. Re-exported from
client.py so existing imports keep working.
"""

import json
import logging
import time
from dataclasses import dataclass
from typing import Any, Optional

from ..const import (
    CONF_CCT,
    CONF_DIMMING,
    CONF_ON_OFF,
    CONF_PRODUCT,
    CONF_PROPERTIES,
    CONF_RGBW,
    CONF_SERVICE_MODULES,
)
from ..device_client import DeviceInformation, DeviceStatusData
from .constants import (
    _FRAME_TYPE_AUDIO,
    _FRAME_TYPE_B_FRAME,
    _FRAME_TYPE_I_FRAME,
    _FRAME_TYPE_P_FRAME,
)

_LOGGER = logging.getLogger(__name__)


def _as_int(v: Any) -> Optional[int]:
    """Coerce a cloud-supplied attr value to int, or None if not numeric.

    Cloud/device attributes are untrusted: a non-numeric value must be skipped,
    not raise ValueError/TypeError out of the status-refresh path.
    """
    try:
        return int(v)
    except (ValueError, TypeError):
        return None


def _as_bool(v: Any) -> Optional[bool]:
    """Coerce a 0/1 (int or numeric string) attr to bool, or None if not numeric."""
    i = _as_int(v)
    return None if i is None else bool(i)


#: What ``CameraStatusData.sd_card_state`` and ``async_get_sd_card_info``'s
#: ``state`` can be, None (not known) aside: a card in use, an empty slot, a
#: card the camera wants formatted, and a card it cannot use at all.
SD_CARD_STATES = ("ok", "none", "needs_format", "incompatible")

#: Element 4 of ``SDcardBaseInfo`` as the vendor's app reads it. 0 is a good
#: card only when element 0 says that there is one: a measured A000088 with an
#: empty slot answers ``[false, 0, 0, 0, 0]``.
_SD_CARD_CODES = {1: "none", 2: "needs_format", 3: "incompatible", 4: "incompatible"}


def _card_state(exists: Optional[bool], code: Optional[int]) -> Optional[str]:
    """One of ``SD_CARD_STATES``, or None for a value nobody has explained."""
    if code == 0 and exists is not None:
        return "ok" if exists else "none"
    return None if code is None else _SD_CARD_CODES.get(code)


def _card_present(exists: Optional[bool], state: Optional[str]) -> Optional[bool]:
    """Is an SD card in the slot? None means nobody said.

    The state decides where it is known. A camera says "no card" and "needs
    formatting" together for a card it cannot use (A001513 firmware), and a
    card that needs formatting is in the slot.
    """
    return exists if state is None else state != "none"


def _card_reading(attr: dict) -> "tuple[Optional[bool], Optional[int]]":
    """The camera's "is there a card" and its state code; None: it did not say.

    Three states, and the third is the point. Of seven cameras measured
    2026-08-12, one reported ``SDcardExistFlag: true``, two reported ``false``,
    and four carried neither key - including an A000088, the same model as all
    three that did report. So a missing key cannot mean "this model cannot say";
    it means we do not know, and anything that reads it as "no card" would tell
    someone with a working camera that their slot is empty.

    ``SDcardExistFlag`` wins where it exists. ``SDcardBaseInfo`` is the fallback
    and arrives as a STRING holding a JSON array - element 0 agreed with the
    flag on every camera carrying both. Element 4 is the state code. Elements 1
    to 3 are not decoded: ``30432`` is plausibly a 32 GB card's total MB and
    plausibly something else, and a guess does not belong in a public data model.
    """
    exists = _as_bool(attr.get("SDcardExistFlag"))
    raw = attr.get("SDcardBaseInfo")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raw = None
    if not isinstance(raw, (list, tuple)) or not raw:
        return exists, None
    if exists is None:
        exists = _as_bool(raw[0])
    return exists, _as_int(raw[4]) if len(raw) > 4 else None


#: ``nightVisionMode`` as the cameras act on it: 1 is the DAY picture and 2 the
#: night one, and on the A001064 3 the colour one lit by its white light (the firmware of all three models: 1 goes to nightvision_forceday,
#: 2 to nightvision_forcenight). A read-back cannot show a mix-up, as the number
#: is stored either way.
NIGHT_VISION_NAMES = {0: "auto", 2: "on", 1: "off", 3: "color"}

#: ``batteryMode`` of the A001513 by what each does (V3.01.03, 0x45f3d4):
#: ``custom`` keeps the clip length and pause that were set; ``saver`` switches
#: motion detection off below 20 % and on again from 51 %, while the setting goes
#: on reading "on"; ``standard`` never does. 0 stops motion detection and is
#: confirmed as a success, so it is not offered.
BATTERY_MODES = {1: "custom", 2: "saver", 3: "standard"}

#: ``SdcardRecord_Type``, the same on all three models.
CARD_RECORDING = {0: "continuous", 1: "events"}

#: ``autoLightTimer`` in seconds (A001064).
AUTO_LIGHT_DURATIONS = {0: 30, 1: 60, 2: 90}


class CameraStatusData(DeviceStatusData):
    """Core status plus camera fields; accepts both typed-model and dict updates."""

    # Restore None-as-unknown semantics: the core defaults (red/2700K/100)
    # would otherwise be pushed to consumers as real state before the first
    # getDevAttrReq reply arrives.
    rgdb: "int | None" = None
    rgbw: "tuple[int, int, int, int] | None" = None
    cct: "int | None" = None
    dimming: "int | None" = None

    # Camera-specific fields (None = unknown/not yet queried)
    motion_detection: Optional[bool] = None
    motion_sensitivity: Optional[int] = None  # MotionDetection_Sen 1-5
    status_led: Optional[bool] = None
    #: Timestamp/OSD overlay burned into the video (OSDEnable).
    osd_timestamp: Optional[bool] = None
    #: Floodlight automation (autoLightEnable). The vendor app labels this
    #: "When Someone Appears" -- it is the person-triggered light, not a
    #: generic schedule, and the three fields below are its settings.
    auto_light: Optional[bool] = None
    #: How the light behaves when it triggers: "constant" or "flash"
    #: (lightBehavior 0/1). An unmodelled number is carried through as itself.
    light_behavior: Optional[str] = None
    #: How long the light stays on after a trigger, in seconds (LingerDuration).
    light_linger_duration: Optional[int] = None
    #: Floodlight level 10-100 (Dimming). Kept apart from `dimming`, which is
    #: the light platform's brightness -- see _LIGHT_ONLY_ATTR_KEYS.
    light_brightness: Optional[int] = None
    #: Spoken prompts from the camera speaker (voiceEnable).
    voice_prompts: Optional[bool] = None
    #: HDR (HDRStatus).
    hdr: Optional[bool] = None
    microphone: Optional[bool] = None
    #: The camera's own power switch (``TurnOnOff``, the app's live-screen
    #: switch). Off, the camera answers MQTT (properties can still be written)
    #: but refuses to stream: a webrtcReq gets no answer (measured 2026-11-09
    #: on an A000088). None until the cloud has reported it.
    #: Stays None on a model whose firmware ignores the switch.
    powered: Optional[bool] = None
    #: Whether ``TurnOnOff`` means anything on this camera
    #: (``ModelProfile.power_switch``, set by the client).
    has_power_switch: bool = True
    night_vision_mode: Optional[str] = None  # "auto" | "on" | "off"
    ir_light: Optional[bool] = None  # nightVisionIRLight 0/1
    floodlight: Optional[bool] = None
    ptz_tracking: Optional[bool] = None
    siren: bool = False
    #: 0-100 in steps of 25: the camera's five volume steps (SoundLevel 0-4).
    speaker_volume: Optional[int] = None
    #: The step a stored value above 4 plays at (ModelProfile).
    volume_over_range: int = 2
    #: The picture turned upside down, for a ceiling mount (VideoAngle 180).
    picture_flipped: Optional[bool] = None
    #: How long the automatic light stays on, in seconds (autoLightTimer).
    auto_light_duration: Optional[int] = None
    # Diagnostic / read-only camera fields
    battery_remaining: Optional[int] = None  # Battery_remaining 0-100 (%)
    #: Battery cameras report ``charging`` in their cloud properties ("0" on
    #: both A001513s, 2026-12-05). The app shows its charging icon exactly when
    #: it equals "1" (NewLiveFragment, both call sites), so that is the test
    #: here too. None on a camera that does not report it (every mains model).
    charging: Optional[bool] = None
    #: The battery is flat (``lowPowerStatus`` 1): only charging wakes the camera,
    #: so a wake or a live view cannot work. The A001513 says so at 0 % and under
    #: 3480 mV, and takes it back from 3 % and 3511 mV (V3.01.03). None on a
    #: camera that does not report it.
    battery_flat: Optional[bool] = None
    #: One of ``BATTERY_MODES``, or the number of one that is not known. The
    #: A000088 reports one too, and has no battery.
    battery_mode: Optional[str] = None
    #: How long a battery camera records a detection, and waits after one, in
    #: seconds (videoRecordDuration, videoRecordInterval).
    clip_length: Optional[int] = None
    clip_pause: Optional[int] = None
    #: What goes on the SD card: ``events`` or ``continuous`` (SdcardRecord_Type).
    card_recording: Optional[str] = None
    occupancy: Optional[bool] = None  # Occupancy live presence
    # SDcardStatus, as sent. "0" with a card and "1" without on an A000088
    # (3/3): very probably the state code of SDcardBaseInfo[4], where 0 is good,
    # but that has not been traced, so nothing here is derived from it.
    sd_card_status: Optional[str] = None
    # Tri-state: True in the slot (usable or not), False slot empty, None nobody
    # said. From SDcardExistFlag/SDcardBaseInfo.
    sd_card_present: Optional[bool] = None
    #: One of ``SD_CARD_STATES``, or None: not reported, or a code not known.
    sd_card_state: Optional[str] = None
    wifi_rssi: Optional[int] = None  # networkRssi (dBm), cloud property

    def update(self, attr) -> None:
        if attr is None:
            return
        if not isinstance(attr, dict):
            # Typed DeviceAttr model from the core local-control receive path.
            # Guard: a malformed payload.attr (non-dict, non-model) must not
            # kill the caller's receive loop.
            if not hasattr(attr, "OnOff"):
                return
            super().update(attr)
            return
        # Dict path: camera attributes ONLY.  Light keys (OnOff/Dimming/RGBW/
        # CCT) are handled by the typed-model path in the core; the dict
        # feeders either strip them (update_from_camera_attributes) or have
        # already applied them via the model (receive_data raw-dict pass).
        # Camera attributes
        # Every conversion goes through _as_int/_as_bool so a malformed value
        # from the cloud (e.g. "on" where 0/1 is expected) is skipped rather than
        # raising out of update() and aborting the whole status refresh.
        if (b := _as_bool(attr.get("MotionDetection_Enable"))) is not None:
            self.motion_detection = b
        if (i := _as_int(attr.get("MotionDetection_Sen"))) is not None:
            self.motion_sensitivity = i
        if (b := _as_bool(attr.get("LedOnOff"))) is not None:
            self.status_led = b
        # Only on an actual reading, like every field here: attribute pushes
        # are partial, so a motion notif carrying none of these keys must not
        # clear what the last full poll established.
        if (b := _as_bool(attr.get("OSDEnable"))) is not None:
            self.osd_timestamp = b
        if (b := _as_bool(attr.get("autoLightEnable"))) is not None:
            self.auto_light = b
        if (v := attr.get("lightBehavior")) is not None:
            lb = _as_int(v)
            # Same shape as nightVisionMode: name the values we know and carry
            # anything else through, so a firmware that grows a third mode
            # cannot be reported as one of the two we do know.
            self.light_behavior = (
                {0: "constant", 1: "flash"}.get(lb, str(lb))
                if lb is not None
                else str(v)
            )
        if (i := _as_int(attr.get("LingerDuration"))) is not None:
            self.light_linger_duration = i
        if (b := _as_bool(attr.get("voiceEnable"))) is not None:
            self.voice_prompts = b
        if (b := _as_bool(attr.get("HDRStatus"))) is not None:
            self.hdr = b
        if (b := _as_bool(attr.get("micEnable"))) is not None:
            self.microphone = b
        if self.has_power_switch and (b := _as_bool(attr.get("TurnOnOff"))) is not None:
            self.powered = b
        if (v := attr.get("nightVisionMode")) is not None:
            nv = _as_int(v)
            if nv is not None:
                self.night_vision_mode = NIGHT_VISION_NAMES.get(nv, str(nv))
            else:
                # Camera may send string "on"/"off"/"auto" instead of 0/1/2
                self.night_vision_mode = str(v)
        if (b := _as_bool(attr.get("nightVisionIRLight"))) is not None:
            self.ir_light = b
        if (b := _as_bool(attr.get("LightOnOff"))) is not None:
            self.floodlight = b
        if (b := _as_bool(attr.get("trackingMode"))) is not None:
            self.ptz_tracking = b
        if (i := _as_int(attr.get("SoundLevel"))) is not None:
            step = i if 0 <= i <= 4 else self.volume_over_range
            self.speaker_volume = step * 25
        if (i := _as_int(attr.get("VideoAngle"))) is not None:
            self.picture_flipped = i == 180
        if (i := _as_int(attr.get("autoLightTimer"))) in AUTO_LIGHT_DURATIONS:
            self.auto_light_duration = AUTO_LIGHT_DURATIONS[i]
        # Diagnostic / read-only
        if (i := _as_int(attr.get("Battery_remaining"))) is not None:
            self.battery_remaining = i
        if (c := attr.get("charging")) is not None and str(c).strip() != "":
            self.charging = str(c).strip() == "1"
        if (i := _as_int(attr.get("lowPowerStatus"))) is not None:
            self.battery_flat = i == 1
        if (i := _as_int(attr.get("batteryMode"))) is not None:
            self.battery_mode = BATTERY_MODES.get(i, str(i))
        if (i := _as_int(attr.get("videoRecordDuration"))) is not None:
            self.clip_length = i
        if (i := _as_int(attr.get("videoRecordInterval"))) is not None:
            self.clip_pause = i
        if (i := _as_int(attr.get("SdcardRecord_Type"))) in CARD_RECORDING:
            self.card_recording = CARD_RECORDING[i]
        if (b := _as_bool(attr.get("Occupancy"))) is not None:
            self.occupancy = b
        if (v := attr.get("SDcardStatus")) is not None:
            self.sd_card_status = str(v)
        # Only overwrite on an actual reading. Attribute pushes are partial - a
        # motion notif carries no card keys - so a silent update must leave what
        # the last full poll established alone.
        exists, code = _card_reading(attr)
        if code is not None:
            self.sd_card_state = _card_state(exists, code)
            if (b := _card_present(exists, self.sd_card_state)) is not None:
                self.sd_card_present = b
        elif exists is not None and self.sd_card_state not in (
            "needs_format",
            "incompatible",
        ):
            # No code beside it. It cannot tell an unusable card from an empty
            # slot, so it does not undo a reading that could; any other state
            # it contradicts is out of date.
            self.sd_card_present = exists
            if self.sd_card_state != ("ok" if exists else "none"):
                self.sd_card_state = None
        if (i := _as_int(attr.get("networkRssi"))) is not None:
            self.wifi_rssi = i

    # Cloud "properties" keys that belong to lights, not cameras.  A camera's
    # image "Dimming" must not be read as a light brightness (and could TypeError
    # if non-numeric), so exclude the light-only keys when populating a camera.
    _LIGHT_ONLY_ATTR_KEYS = (CONF_ON_OFF, CONF_DIMMING, CONF_RGBW, CONF_CCT)

    def update_from_camera_attributes(self, attrs: dict) -> None:
        """Populate camera fields from a camera attribute / cloud-properties dict.

        Accepts either a setDevAttrNotif ``attr`` dict or a cloud device
        ``properties`` dict - both share the same camera attribute keys
        (Battery_remaining, Occupancy, SDcardStatus, MotionDetection_*, ...).
        """
        # Dimming is filtered out below because on a LIGHT it is the entity's
        # brightness, and a camera's must never be read as one. On a camera it
        # is nonetheless a real setting -- the floodlight's level, 10-100 in the
        # device profile, and what the app's Brightness page writes -- so read
        # it here into its own field rather than letting the filter lose it.
        if (i := _as_int(attrs.get(CONF_DIMMING))) is not None:
            self.light_brightness = i
        self.update(
            {k: v for k, v in attrs.items() if k not in self._LIGHT_ONLY_ATTR_KEYS}
        )


@dataclass(frozen=True)
class FirmwareInfo:
    """What the cloud's firmware version list says about one camera.

    ``installed_version`` and ``latest_version`` are the list entry's
    ``oldVersion`` and ``newVersion``, as sent. The vendor app offers an update
    exactly when the two differ. ``release_notes`` is None: the entry is not
    known to carry any text.
    """

    installed_version: Optional[str]
    latest_version: Optional[str]
    release_notes: Optional[str] = None

    @property
    def update_available(self) -> bool:
        """The app's own rule: both known, and not the same string."""
        return (
            self.installed_version is not None
            and self.latest_version is not None
            and self.installed_version != self.latest_version
        )


def parse_firmware_version_list(message: Any) -> Optional[FirmwareInfo]:
    """A ``getVerListResp`` message as a :class:`FirmwareInfo`, else None.

    The app reads ``payload.verList[0]`` and takes ``newVersion`` and
    ``oldVersion`` from it, nothing else. The reply is remote data, so every
    level is checked; an empty list, a missing key or a non-string version
    yields None, which callers read as "unknown".
    """
    if not isinstance(message, dict):
        return None
    payload = message.get("payload")
    ver_list = payload.get("verList") if isinstance(payload, dict) else None
    if not isinstance(ver_list, list) or not ver_list:
        return None
    entry = ver_list[0]
    if not isinstance(entry, dict):
        return None

    def _version(key: str) -> Optional[str]:
        value = entry.get(key)
        return value.strip() if isinstance(value, str) and value.strip() else None

    latest = _version("newVersion")
    if latest is None:
        return None
    return FirmwareInfo(installed_version=_version("oldVersion"), latest_version=latest)


def _firmware_version(device: dict) -> Optional[str]:
    """``firmwareVersion`` from the device record, at the top level or under
    ``deviceInfo``; None when neither carries a non-empty string."""
    for src in (device, device.get("deviceInfo")):
        value = src.get("firmwareVersion") if isinstance(src, dict) else None
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


class CameraDeviceInformation(DeviceInformation):
    """Core device info plus camera fields parsed from the device dict."""

    # Per-device AES-128 key from the API (16-char ASCII).  Hypothesis: used
    # for TUTK IOCtrl encryption in LDS/SDES mode.  Confirmed structure-fit
    # (16B = AES-128).  Needs key from PTZ/L2 cameras to test against pcap.
    aes_key: str
    # Local device access password (TUTK viewPwd candidate)
    device_password: str
    # TUTK IOCtrl direction codes the camera advertises (e.g. [3,6] = left+right
    # for a pan-only camera, [1,2,3,6] = full PTZ).  Empty means unknown - callers
    # should treat unknown as "show all" for backward compatibility.
    ptz_directions: list
    # Every property identity this MODEL declares in its cloud profile - the
    # same list the vendor app gates its settings pages on.  Distinct from the
    # device's `properties` dict, which is what the cloud currently REPORTS and
    # carries defaults for keys the model never implemented: an A000088 reports
    # LingerDuration = "30" and, asked directly over LAN, has no such attribute
    # and ignores writes to it.  Gate a control on this, not on a reported
    # value, whenever offering it on the wrong model would mean a control that
    # acknowledges and does nothing.
    #
    # Empty means the profile was absent or unreadable, which is UNKNOWN rather
    # than "declares nothing" - so a caller that has other evidence a setting
    # works (`Dimming` is real on the A000088 and verified by read-back there,
    # though the profile omits it) should keep using that evidence instead.
    declared_properties: frozenset
    # The firmware version the cloud reports for the device (the app's
    # "Firmware Version"), or None when the record carries none.
    firmware_version: Optional[str]

    @staticmethod
    def _collect_declared_properties(device: dict) -> frozenset:
        """Property identities from the model profile, or empty if unreadable.

        Keyed on ``identity``/``code``, never on ``name``: the profile's display
        name is often a placeholder like
        ``propertyName_lightBehavior_1679075889207132162``, and a name-keyed
        search reported that no model declared a property every model declared.

        The profile is remote data of no guaranteed shape, so every level is
        type-checked rather than trusted; a malformed one yields an empty set
        instead of killing device setup.
        """
        out = set()
        try:
            product = device.get(CONF_PRODUCT)
            modules = (
                product.get(CONF_SERVICE_MODULES) if isinstance(product, dict) else None
            )
            if not isinstance(modules, list):
                return frozenset()
            for service in modules:
                if not isinstance(service, dict):
                    continue
                props = service.get(CONF_PROPERTIES)
                if not isinstance(props, list):
                    continue
                for prop in props:
                    if not isinstance(prop, dict):
                        continue
                    ident = prop.get("identity") or prop.get("code")
                    if isinstance(ident, str) and ident:
                        out.add(ident)
        except Exception:
            return frozenset()
        return frozenset(out)

    def __init__(self, device: dict[str, Any]) -> None:
        super().__init__(device)
        # aesKey is a list in the API response; take first entry
        _aes = device.get("aesKey") or []
        self.aes_key = (
            _aes[0] if isinstance(_aes, list) and _aes else (str(_aes) if _aes else "")
        )
        self.device_password = device.get("password") or ""
        self.ptz_directions = []
        self.declared_properties = self._collect_declared_properties(device)
        self.firmware_version = _firmware_version(device)
        if CONF_PRODUCT in device and CONF_SERVICE_MODULES in device[CONF_PRODUCT]:
            for service in device[CONF_PRODUCT][CONF_SERVICE_MODULES]:
                for prop in service.get(CONF_PROPERTIES) or []:
                    if prop.get("code") == "ptzDirection":
                        raw = prop.get("allowedValues")
                        try:
                            codes = json.loads(raw) if isinstance(raw, str) else raw
                            if isinstance(codes, list):
                                self.ptz_directions = [int(c) for c in codes]
                        except Exception:
                            _LOGGER.debug(
                                "swallowed exception in %s", "__init__", exc_info=True
                            )


@dataclass
class VideoFrame:
    # frame_type: 2=P-frame  3=B-frame  4=I-frame/keyframe  5=audio
    # audio_codec: 0=N/A  1=G.711A  (meaningful only when frame_type==5)
    # timestamp: server-side PTS in milliseconds
    # is_encrypted: True when sub-frame encryption byte was non-zero
    # data: raw H.264 NAL bytes (video) or G.711A bytes (audio)
    frame_type: int
    audio_codec: int
    timestamp: int
    is_encrypted: bool
    data: bytes

    @property
    def is_video(self) -> bool:
        return self.frame_type in (
            _FRAME_TYPE_P_FRAME,
            _FRAME_TYPE_B_FRAME,
            _FRAME_TYPE_I_FRAME,
        )

    @property
    def is_keyframe(self) -> bool:
        return self.frame_type == _FRAME_TYPE_I_FRAME

    @property
    def is_audio(self) -> bool:
        return self.frame_type == _FRAME_TYPE_AUDIO


#: How long a local TurnOnOff write outranks the cloud's report of it.
_POWER_WRITE_GRACE_S = 60.0


def _camera_powered_off(dev: Any) -> bool:
    """True when the camera's own power switch (``TurnOnOff``) is off.

    Off, the camera is reachable over MQTT but will not answer a stream
    request, so the serve loops treat it as they treat a cloud-offline camera:
    expected open failures at DEBUG, and a pause instead of retries until it
    is switched back on. None (not yet reported) is not off."""
    write = getattr(dev, "_power_write", None)
    if write is not None and time.monotonic() - write[0] < _POWER_WRITE_GRACE_S:
        # The owner just switched it; a poll in flight may still carry the
        # old value. The write wins for a while.
        return write[1] is False
    return getattr(getattr(dev, "status", None), "powered", None) is False


def _cloud_says_unavailable(dev: Any) -> bool:
    """Offline by the cloud's explicit report, switched off by its owner, or
    out of battery: the states in which opening a stream is known to be futile."""
    return (
        _cloud_reports_offline(dev) or _camera_powered_off(dev) or _battery_is_flat(dev)
    )


def _battery_is_flat(dev: Any) -> bool:
    """True when the camera has said that only charging wakes it.

    Not once it says it is charging: it reports the end of the state only when
    it is awake again, so the last word on it can be an old one."""
    status = getattr(dev, "status", None)
    return (
        getattr(status, "battery_flat", None) is True
        and getattr(status, "charging", None) is not True
    )


def _cloud_reports_offline(dev: Any) -> bool:
    """True only when the cloud has explicitly reported ``dev`` offline.

    ``DeviceStatusData.online`` defaults to False, which must not read as
    "offline": only once ``update_status_from_device`` has seen an ``online``
    flag (``_cloud_online_explicit``) does a False mean the cloud says the
    camera is gone. The serve loops' offline pause, the open-failure log level
    and the reboot guard all ask this same question."""
    return (not dev.status.online) and getattr(dev, "_cloud_online_explicit", False)
