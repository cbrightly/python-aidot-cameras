"""Camera device-control methods, split out of CameraMixin.

A behavior-preserving mixin holding the high-level control setters (lights,
siren, mic, LED, night-vision, PTZ, resolution, etc.). They issue commands via
the inherited async_set_device_attribute / async_trigger_device_action, so this
mixin must be combined into CameraMixin (it is not usable standalone).
"""

import asyncio
import json
import logging
import struct
import time

from collections.abc import Iterable
from typing import Any, Callable, Coroutine, Optional

from .constants import (
    _PTZ_DIR_CODES,
    _STREAM_QUALITY,
    IOTYPE_USER_IPCAM_PTZ_COMMAND,
    IOTYPE_USER_IPCAM_SETSTREAMCTRL_REQ,
    IOTYPE_USER_IPCAM_SETSTREAMCTRL_RESP,
)
from ._seq import _ap_seq
from .models import (
    AUTO_LIGHT_DURATIONS,
    BATTERY_MODES,
    CARD_RECORDING,
    NIGHT_VISION_NAMES,
    FirmwareInfo,
    _card_present,
    _card_reading,
    _card_state,
    _cloud_reports_offline,
    parse_firmware_version_list,
)
from .live_view import (
    SUB_STREAM_CLIENT_CLASS,
    gets_main_stream,
    main_stream_on,
)
from .model_profiles import model_profile_of
from .stream_health import _tracker_of
from .zones import (
    MAX_ZONES,
    Zone,
    checked_zones,
    first_roi,
    positions_from_zones,
    unread_zones,
    zones_from_positions,
)

_LOGGER = logging.getLogger(__name__)

#: The commands of ``_to_the_end`` still running: the loop keeps only a weak
#: reference to a task.
_RUNNING: "set[asyncio.Task]" = set()


async def _to_the_end(
    lock: asyncio.Lock, body: "Callable[[], Coroutine[Any, Any, Any]]"
) -> Any:
    """Run ``body`` alone under ``lock``, and to its end even when the caller
    is cancelled: for commands that leave the camera in a state nobody wants
    when they stop half way. A caller cancelled before its turn sends nothing.
    """
    await lock.acquire()
    task = asyncio.create_task(body())
    _RUNNING.add(task)

    def _done(ended: asyncio.Task) -> None:
        _RUNNING.discard(ended)
        lock.release()

    task.add_done_callback(_done)
    return await asyncio.shield(task)


#: How the floodlight behaves when the camera sees someone, by the name the
#: vendor app prints against each value. From the cloud device profile
#: (LK.IPC.A001513): ``lightBehavior`` is an enum with allowedValues
#: ``Constant=0, Flash=1``, default 0.
LIGHT_BEHAVIORS = {"constant": 0, "flash": 1}

#: How long the floodlight stays on after it triggers, in seconds. The camera
#: enumerates exactly these four (``LingerDuration``, default 30) -- it is not a
#: free range, and a value outside the set is accepted on the wire and ignored,
#: which would leave a control reporting a setting the camera never applied.
LIGHT_LINGER_DURATIONS = (20, 30, 40, 50)

#: The switch inside ``all_sound``, whose value is an object: it stands
#: beside ``surroundSound_level``, and the camera sets both to 0 when it is
#: sent a plain flag instead (A001064 V3.05.25; the A000088 has the names).
_SOUND_LEVEL_SWITCH = "surroundSound_enable"

#: From the answer to a new brightness until the light is put out again.
_LAMP_LIT_S = 1.0

#: What the app sends when its pan button goes down, and how often it repeats
#: the direction while it is held (NewLivePresenter.startPtzMove).
_PTZ_HOLD_START = 0x14
_PTZ_HOLD_REPEAT_S = 0.2

#: What :meth:`async_set_clip_length` and :meth:`async_set_clip_pause` take, in
#: seconds.
CLIP_LENGTH_MIN = 10
CLIP_LENGTH_MAX = 60
CLIP_PAUSE_MAX = 300

#: How long the siren sounds for one command, in seconds: what the app asks for.
SIREN_DURATION_S = 30
#: The longest it is asked to.
SIREN_LONGEST_S = 600

#: The floodlight level the camera accepts (``Dimming``: min 10, max 100).
#: The floor is 10, not 0: 0 is out of range rather than "off", and off is
#: LightOnOff.
LIGHT_BRIGHTNESS_MIN = 10
LIGHT_BRIGHTNESS_MAX = 100

#: How long to wait for the camera's SETSTREAMCTRL ack. Measured 0.01-0.03s; short so a control call never holds up a view.
_SETSTREAMCTRL_ACK_S = 1.5


def siren_seconds(duration: float) -> int:
    """How long the siren sounds when asked for ``duration`` seconds: 1-600,
    rounded up to the next 30. An A001513 plays a 30 s recording that many times
    over, and nothing below 30."""
    return -(-max(1, min(SIREN_LONGEST_S, int(duration))) // 30) * 30


def control_session(dev):
    """The session a control on ``dev`` rides: the serve loop's, else the one
    the last ``async_open_webrtc_stream`` returned while it is still up.

    The serve loop (Home Assistant's path) records its session on
    ``_stream_session``; a caller of the public open used to find every
    control answering "not streaming" with frames flowing, because that
    session was never recorded anywhere (live_validate worked around it by
    setting the private attribute itself). A session whose teardown has begun
    (``_stop_task`` set) no longer counts. A function rather than only a
    method so a path that is handed a bare client-like object (the speaker
    path's tests do) reads it the same way.
    """
    session = getattr(dev, "_stream_session", None)
    if session is not None:
        return session
    session = getattr(dev, "_direct_session", None)
    if session is None:
        return None
    if not _session_is_live(session):
        # Stopped, or died on its own (the camera closed, ICE failed): not a
        # session to ride, and not worth keeping alive either.
        dev._direct_session = None
        return None
    return session


def _session_is_live(session) -> bool:
    """A session whose teardown has not begun and whose peer connection, if it
    has one, is not closed or failed. An SDES session has no peer connection
    to read; its stop is the only signal."""
    if getattr(session, "_stop_task", None) is not None:
        return False
    pc = getattr(session, "_pc", None)
    state = getattr(pc, "connectionState", None) if pc is not None else None
    return state not in ("closed", "failed")


class _CameraControlsMixin:
    """Device-control setters mixed into CameraMixin."""

    async def async_set_motion_detection(self, enabled: bool) -> bool:
        """Enable or disable the camera's motion detection."""
        # A number, like every attribute: the cameras read cJSON's valueint and
        # never look at the type, so a string is 0 to them and "1" switched the
        # detection off (all three models' firmware). The app's getString() is
        # how it reads the cloud's copy, not what the camera takes.
        return await self.async_set_device_attribute(
            "MotionDetection_Enable", 1 if enabled else 0
        )

    #: What was last asked of the lamp by hand, how often, and how many of those
    #: commands are on their way (``async_set_light_brightness``).
    _lamp_asked = False
    _lamp_commands = 0
    _lamp_busy = 0

    async def async_set_floodlight(self, on: bool, brightness: int = 100) -> bool:
        """Turn the floodlight on/off (with optional 0-100 brightness)."""
        # LightOnOff alone. Until 1.9.1 autoLightEnable was set to 0 first, on a
        # measurement of 2026-05-05 that cameras ignore the light command while
        # that automation is on. Nothing put it back, so one press ended the
        # automation for good. The firmware of all three models goes straight to
        # the lamp without looking at it, and on 2026-12-27 A000088 and A001513
        # lamps were lit by a command with the automation on.
        self._lamp_asked = bool(on)
        self._lamp_commands += 1
        self._lamp_busy += 1
        try:
            ok = await self.async_set_device_attribute("LightOnOff", 1 if on else 0)
        finally:
            self._lamp_busy -= 1
        if ok and on and brightness != 100:
            await self.async_set_device_attribute(
                "Dimming",
                max(LIGHT_BRIGHTNESS_MIN, min(LIGHT_BRIGHTNESS_MAX, brightness)),
            )
        return ok

    async def async_set_status_led(self, enabled: bool) -> bool:
        """Turn the camera's status LED on or off."""
        return await self.async_set_device_attribute("LedOnOff", 1 if enabled else 0)

    async def async_set_osd_timestamp(self, enabled: bool) -> bool:
        """Show or hide the timestamp overlay burned into the video (OSDEnable)."""
        return await self.async_set_device_attribute("OSDEnable", 1 if enabled else 0)

    async def async_set_auto_light(self, enabled: bool) -> bool:
        """Turn the light-up-when-someone-appears automation on or off.

        This is ``autoLightEnable``, which the vendor app labels "When Someone
        Appears" (or "When Someone Appears at Night" on some models -- that is
        which label the app prints for the model, not a separate setting).
        """
        return await self.async_set_device_attribute(
            "autoLightEnable", 1 if enabled else 0
        )

    async def async_set_light_behavior(self, behavior: str) -> bool:
        """Set how the light behaves when it triggers: "constant" or "flash".

        This looked for a while like an attribute the camera would not accept:
        the write acked and the value never moved, across both models, as int
        and as string, armed and disarmed. It was none of those. A battery
        camera was never given time to wake before the command arrived behind
        its own wake, and every one of those attempts went to a sleeping
        camera. Fixed in ``1.0.0rc18``; the write now lands on a sleeping
        camera, verified by read-back.

        Only the A001513 declares ``lightBehavior`` in its model profile. An
        A000088 carries a value for it in the cloud's property list and, asked
        directly over LAN, has no such attribute at all - so a control must be
        gated on the profile, not on a reported value.

        Refuses a name the camera does not offer rather than sending it: the
        attribute is an enum, and an out-of-range write is accepted silently.
        """
        try:
            value = LIGHT_BEHAVIORS[behavior]
        except KeyError:
            raise ValueError(
                f"unknown light behavior {behavior!r}; "
                f"expected one of {sorted(LIGHT_BEHAVIORS)}"
            ) from None
        return await self.async_set_device_attribute("lightBehavior", value)

    async def async_set_light_linger_duration(self, seconds: int) -> bool:
        """Set how long the light stays on after it triggers, in seconds."""
        if seconds not in LIGHT_LINGER_DURATIONS:
            raise ValueError(
                f"unsupported linger duration {seconds!r}; "
                f"the camera offers {list(LIGHT_LINGER_DURATIONS)}"
            )
        return await self.async_set_device_attribute("LingerDuration", seconds)

    _brightness_lock: "Optional[asyncio.Lock]" = None

    async def async_set_light_brightness(self, level: int) -> bool:
        """Set the floodlight level (10-100), clamped to what the camera takes.

        Separate from :meth:`async_set_floodlight`'s optional brightness, which
        is part of turning the light on by hand; this is the level the camera
        uses when its own automation fires.

        The camera lights its lamp to show the new level; the vendor app says
        so on its brightness page. A light that was not on is put out again,
        also when the caller is cancelled, unless :meth:`async_set_floodlight`
        switched it on meanwhile. False when that failed, and the light then
        reads on. Whether it was on is what the status last said: a light
        switched on elsewhere a moment before is put out too.
        """
        level = max(LIGHT_BRIGHTNESS_MIN, min(LIGHT_BRIGHTNESS_MAX, int(level)))
        if self._brightness_lock is None:
            self._brightness_lock = asyncio.Lock()
        # One at a time: the second of two would take the light that the first
        # is about to put out for one that was on.
        return await _to_the_end(
            self._brightness_lock, lambda: self._set_light_brightness(level)
        )

    async def _set_light_brightness(self, level: int) -> bool:
        commands = self._lamp_commands
        wanted = self._lamp_asked if self._lamp_busy else self.status.floodlight
        if not await self.async_set_device_attribute("Dimming", level):
            return False
        if self._lamp_commands != commands:
            wanted = self._lamp_asked
        if wanted:
            return True
        # The answer may be here before the lamp is lit and before the camera
        # reports it lit: "off" has to come after both.
        await asyncio.sleep(_LAMP_LIT_S)
        if self._lamp_commands != commands:
            wanted = self._lamp_asked
        if wanted or await self.async_set_device_attribute("LightOnOff", 0):
            return True
        _LOGGER.warning(
            "light brightness: %s was set, and its light may have stayed on",
            self.device_id,
        )
        self.status.floodlight = True
        return False

    async def async_set_voice_prompts(self, enabled: bool) -> bool:
        """Enable or disable spoken prompts from the camera speaker (voiceEnable)."""
        return await self.async_set_device_attribute("voiceEnable", 1 if enabled else 0)

    async def async_set_hdr(self, enabled: bool) -> bool:
        """Enable or disable HDR (HDRStatus)."""
        return await self.async_set_device_attribute("HDRStatus", 1 if enabled else 0)

    @property
    def has_power_switch(self) -> bool:
        """Whether this camera acts on its power switch (``async_set_power``)."""
        return model_profile_of(self).power_switch

    async def async_set_power(self, on: bool) -> bool:
        """Switch the camera itself on or off (``TurnOnOff``, the app's
        live-screen power switch).

        Off, the camera stays on MQTT and keeps answering property writes, but
        will not stream: a webrtcReq gets no answer until it is switched back
        on (measured 2026-11-09 on an A000088: off at once, no webrtcResp in
        30 s; on, a stream opened in 15 s). The serve loops read
        ``status.powered`` and pause rather than retry while it is off, so the
        state is recorded here as soon as the write is acknowledged, ahead of
        the camera's own report.

        False, with nothing sent, on a model whose firmware takes the write
        and ignores it (``ModelProfile.power_switch``; ``has_power_switch``).
        What stops such a camera recording is its motion detection
        (:meth:`async_set_motion_detection`).
        """
        if not self.has_power_switch:
            _LOGGER.warning(
                "camera %s: this model has no power switch: its firmware accepts "
                "the setting and ignores it. Turn its motion detection off instead",
                self.device_id,
            )
            return False
        ok = await self.async_set_device_attribute("TurnOnOff", 1 if on else 0)
        if ok:
            self.status.powered = on
            # A device-list poll that was in flight can still carry the old
            # value; _camera_powered_off prefers this write for a while.
            self._power_write = (time.monotonic(), on)
            # stream_health reads the switch: tell its listeners.
            _tracker_of(self).notify()
        return ok

    async def async_set_microphone(self, enabled: bool) -> bool:
        """Enable or disable the camera's microphone."""
        # micEnable: 1=on (default), 0=off
        return await self.async_set_device_attribute("micEnable", 1 if enabled else 0)

    async def async_set_speaker_volume(self, level: int) -> bool:
        """Set the camera's speaker volume, 0-100, to the nearest of its five steps.

        SoundLevel is 0-4 on every model. A larger number is not a louder one:
        it is the middle step, or on an A001513 the loudest (their firmware).
        """
        return await self.async_set_device_attribute(
            "SoundLevel", (max(0, min(100, int(level))) + 12) // 25
        )

    async def async_set_picture_flipped(self, flipped: bool) -> bool:
        """Turn the picture upside down, for a camera mounted that way.

        ``VideoAngle``: the cameras act on 0 and 180 and ignore other angles.
        """
        return await self.async_set_device_attribute(
            "VideoAngle", 180 if flipped else 0
        )

    async def async_set_auto_light_duration(self, seconds: int) -> bool:
        """How long the automatic light stays on: 30, 60 or 90 s (A001064)."""
        steps = {s: n for n, s in AUTO_LIGHT_DURATIONS.items()}
        if seconds not in steps:
            raise ValueError(
                f"unsupported light duration {seconds!r}; one of {sorted(steps)}"
            )
        return await self.async_set_device_attribute("autoLightTimer", steps[seconds])

    @property
    def has_color_night_vision(self) -> bool:
        """Whether night vision has a 'color' mode, lit by the white light."""
        return model_profile_of(self).color_night_vision

    async def async_set_siren(self, on: bool, duration: int = SIREN_DURATION_S) -> bool:
        """Turn the camera's siren on or off.

        ``duration`` is in seconds; :func:`siren_seconds` is what it comes to.
        """
        seconds = siren_seconds(duration)
        # Siren uses devActionReq(action="playSound", in=[on,1,30])
        # in[0]=1/0, in[1]=type?, in[2]=duration seconds
        result = await self.async_trigger_device_action(
            "playSound", [1 if on else 0, 1, seconds]
        )
        # It stops by itself after that long. The camera says so on its own
        # topic (sirenRing 0; async_watch_attributes), and a consumer that does
        # not watch has to let the state lapse.
        if result:
            self.status.siren = on
        return result

    #: Sound-detection algorithms, in the order the camera reports them. The
    #: camera answers ``soundAlgorithmGet`` with a list of single-key dicts --
    #: ``[{"sound_enable": 0}, {"glass_Break": 0}, {"smoke_T3": 0}, ...]`` --
    #: so the key names come from the camera rather than from us. The vendor
    #: app's own strings name baby_cry and dog_bark alongside these.
    #: ``sound_enable`` is the master switch; the rest are individual detectors.
    SOUND_MASTER_KEY = "sound_enable"

    async def async_get_sound_detection(self) -> "Optional[dict]":
        """Which sound detectors are armed, as ``{key: bool}``.

        ``None`` means the camera did not answer -- unknown, NOT all-off. A
        model that does not implement this replies with a null ``out``, and
        reporting that as a set of disabled switches would invent a state the
        camera never claimed.
        """
        out = await self.async_query_device_action("soundAlgorithmGet")
        if not isinstance(out, list):
            return None
        flags: dict = {}
        for item in out:
            if isinstance(item, dict):
                for key, value in item.items():
                    if isinstance(value, dict):
                        # all_sound: a switch and a level, not a flag.
                        value = value.get(_SOUND_LEVEL_SWITCH)
                    flags[key] = bool(value)
        return flags or None

    async def async_set_sound_detection(self, key: str, enabled: bool) -> bool:
        """Arm or disarm one sound detector.

        Read-modify-write: the camera is asked for the current list and gets
        the same structure back with one flag changed. The alternative is
        inventing a payload schema for ``soundAlgorithmSet``, and the camera
        reports the shape it wants -- so echo it rather than guess it.
        """
        out = await self._query_awake("soundAlgorithmGet")
        if not isinstance(out, list):
            _LOGGER.warning(
                "sound detection: %s did not report its algorithms; not writing",
                self.device_id,
            )
            return False
        found = False
        payload = []
        for item in out:
            if isinstance(item, dict) and key in item:
                value: Any = 1 if enabled else 0
                if isinstance(item[key], dict):
                    value = {**item[key], _SOUND_LEVEL_SWITCH: value}
                payload.append({key: value})
                found = True
            else:
                payload.append(item)
        if not found:
            _LOGGER.warning(
                "sound detection: %s does not report %r", self.device_id, key
            )
            return False
        return await self.async_trigger_device_action("soundAlgorithmSet", payload)

    #: Detection types the camera reports under ``getRoiHuman``.  Names come
    #: from the camera, not from us -- probed 2026-09-07 on an A000088 and an
    #: A001064, both of which answer with all five.  ``publicZone`` is in the
    #: same dict but is not a detection type; it is carried through untouched.
    DETECTION_TYPE_KEYS = ("humanDetect", "vehicleDetect", "packageDetect", "petDetect")

    @property
    def has_package_detection(self) -> bool:
        """Whether this camera keeps a ``packageDetect`` setting, or only answers
        with one."""
        return model_profile_of(self).package_detection

    async def async_get_detection_types(self) -> "Optional[dict]":
        """Which detection types are armed, as ``{key: bool}``. Without the
        package one on a camera that does not keep it (``has_package_detection``).

        ``None`` means the camera did not answer -- unknown, NOT all-off.  A
        battery A001513 answers nothing at all (measured: a null ``out`` for
        every one of these actions, because it is asleep), and rendering that
        as four switched-off detectors would claim a state it never reported.
        """
        out = await self.async_query_device_action("getRoiHuman")
        roi = (out or {}).get("roi") if isinstance(out, dict) else None
        if not isinstance(roi, list) or not roi or not isinstance(roi[0], dict):
            return None
        return {
            k: bool(v)
            for k, v in roi[0].items()
            if k != "packageDetect" or self.has_package_detection
        }

    async def async_set_detection_type(self, key: str, enabled: bool) -> bool:
        """Arm or disarm one detection type.

        Read-modify-write against the camera's own dict, like
        ``async_set_sound_detection``.  Echoing the structure back matters more
        here than it does for sound: the same dict carries ``publicZone``, which
        is a real per-camera setting (0 on one model and 1 on another in the
        same probe), so rebuilding the payload from our own key list would
        silently reset a setting we do not model.
        """
        if key == "packageDetect" and not self.has_package_detection:
            _LOGGER.warning(
                "camera %s: this model does not keep a package detection setting",
                self.device_id,
            )
            return False
        out = await self._query_awake("getRoiHuman")
        roi = (out or {}).get("roi") if isinstance(out, dict) else None
        if not isinstance(roi, list) or not roi or not isinstance(roi[0], dict):
            _LOGGER.warning(
                "detection types: %s did not report its ROI; not writing",
                self.device_id,
            )
            return False
        current = roi[0]
        if key not in current:
            _LOGGER.warning(
                "detection types: %s does not report %r", self.device_id, key
            )
            return False
        payload = dict(current)
        payload[key] = 1 if enabled else 0
        if "position" in payload:
            # Zones set in the app, in the one form every model takes: the
            # firmware reads a corner that is not a string as an address.
            self._warn_of_unread_zones(payload["position"])
            payload["position"] = positions_from_zones(
                zones_from_positions(payload["position"])[:MAX_ZONES]
            )
        return await self.async_trigger_device_action("setRoiHuman", {"roi": [payload]})

    async def _query_awake(self, action: str, **kwargs: Any) -> Any:
        """The camera's answer to a ``get`` action, a battery camera woken for
        it: twice, as a deep sleeper can need longer than one wake gives it."""
        await self._wake_to_answer()
        out = await self.async_query_device_action(action, **kwargs)
        if out is None and getattr(self, "is_battery_camera", False):
            await self._wake_to_answer(again=True)
            out = await self.async_query_device_action(action, **kwargs)
        return out

    def _warn_of_unread_zones(self, positions: Any) -> None:
        if lost := unread_zones(positions):
            _LOGGER.warning(
                "camera %s: %d of its zones could not be read and will not be "
                "written back: %s",
                self.device_id,
                lost,
                positions,
            )

    #: The privacy zones last read or set, for putting them back when the
    #: camera does not answer (``async_get_privacy_zones``).
    _privacy_zones_known: "Optional[list[Zone]]" = None
    _privacy_lock: "Optional[asyncio.Lock]" = None

    async def _privacy_to_the_end(
        self, body: "Callable[[], Coroutine[Any, Any, Any]]"
    ) -> Any:
        """One reading or setting at a time, and never left half way: a reader
        would put back the zones from before a set, and a caller that is
        cancelled between the question and the zones leaves the cover off."""
        if self._privacy_lock is None:
            self._privacy_lock = asyncio.Lock()
        return await _to_the_end(self._privacy_lock, body)

    async def async_get_privacy_zones(self) -> "Optional[list[Zone]]":
        """The parts of the picture the camera blacks out.

        **Asking uncovers the picture.** ``getRoiPrivacy`` is what the vendor
        app sends when its editor opens, and on every model it takes the cover
        off until zones are set again or the camera restarts (A000088, A001064
        and A001513 firmware). So the zones are set again at once, also when
        the caller is cancelled, and this is for somebody looking at the zones,
        never for polling. A cover that may have stayed off is a warning in
        the log.

        ``None`` means the camera did not answer: unknown, NOT "no zones". It
        may have heard the question all the same, so it is asked once more, and
        then the zones last known are set again. A battery camera is woken for
        this.
        """
        return await self._privacy_to_the_end(self._get_privacy_zones)

    async def _get_privacy_zones(self) -> "Optional[list[Zone]]":
        zones = await self._ask_privacy_zones()
        if zones is None and not getattr(self, "is_battery_camera", False):
            zones = await self._ask_privacy_zones()  # _query_awake did for those
        if zones is not None:
            self._privacy_zones_known = zones
            if zones and not await self._send_privacy_zones(zones):
                self._warn_of_no_cover("read")
            return zones
        known = self._privacy_zones_known
        if known and await self._send_privacy_zones(known):
            _LOGGER.warning(
                "camera %s did not say its privacy zones; the %d last known "
                "were set again",
                self.device_id,
                len(known),
            )
        elif known != []:
            self._warn_of_no_cover("asked for")
        return None

    async def async_set_privacy_zones(self, zones: "Iterable[Zone]") -> bool:
        """Black out these parts of the picture, in place of the ones before.

        None at all shows the whole picture again. At most
        :data:`~aidot_cameras.camera.zones.MAX_ZONES`. True only when the
        camera itself said so; otherwise the zones from before are set again.
        A caller that is cancelled does not stop it.
        """
        wanted = checked_zones(zones)
        return await self._privacy_to_the_end(lambda: self._set_privacy_zones(wanted))

    async def _set_privacy_zones(self, wanted: "list[Zone]") -> bool:
        # Asked first, as the app does, and only for its effect: the A001064
        # does not take the old cover off when zones are set, and can then not
        # draw the new one (V3.05.25). Set whether or not it answers.
        before = await self._ask_privacy_zones()
        if before is None:
            before = self._privacy_zones_known
        if await self._send_privacy_zones(wanted):
            self._privacy_zones_known = wanted
            return True
        # The question took the old cover off. What the camera keeps is now
        # unknown unless it takes the old zones.
        if before and await self._send_privacy_zones(before):
            self._privacy_zones_known = before
        elif before or before is None or wanted:
            self._warn_of_no_cover("set")
        return False

    async def _ask_privacy_zones(self) -> "Optional[list[Zone]]":
        """The camera's own answer, None for none. Takes the cover off."""
        try:
            roi = first_roi(await self._query_awake("getRoiPrivacy", first_answer=True))
        except Exception:
            # It may have been heard: the caller goes on to put the cover back.
            _LOGGER.debug(
                "camera %s: privacy zones not read", self.device_id, exc_info=True
            )
            return None
        if roi is None:
            return None
        self._warn_of_unread_zones(roi.get("position"))
        return zones_from_positions(roi.get("position"))[:MAX_ZONES]

    async def _send_privacy_zones(self, zones: "list[Zone]") -> bool:
        """Whether the camera confirmed them; sent twice to one that is silent."""
        params = {"roi": [{"position": positions_from_zones(zones)}]}
        for again in (False, True):
            try:
                if again:
                    await self._wake_to_answer(again=True)
                said = await self.async_confirm_device_action("setRoiPrivacy", params)
            except Exception:
                _LOGGER.debug(
                    "camera %s: privacy zones not sent", self.device_id, exc_info=True
                )
                continue
            if said is not None:
                return said
        return False

    def _warn_of_no_cover(self, what: str) -> None:
        _LOGGER.warning(
            "camera %s did not confirm its privacy zones after they were %s; "
            "they may not cover the picture until they are saved again or the "
            "camera restarts",
            self.device_id,
            what,
        )

    async def async_get_detection_zones(
        self, *, wake: bool = False
    ) -> "Optional[list[Zone]]":
        """Where the camera looks for people, pets and vehicles; empty when it
        watches the whole picture.

        ``None`` means the camera did not answer: unknown. A battery camera
        answers only while it is awake; ``wake`` wakes it.
        """
        ask = self._query_awake if wake else self.async_query_device_action
        roi = first_roi(await ask("getRoiHuman", first_answer=True))
        if roi is None:
            return None
        if model_profile_of(self).detection_zone_switch and not roi.get("publicZone"):
            return []  # kept by the camera, and not used
        return zones_from_positions(roi.get("position"))

    async def async_set_detection_zones(self, zones: "Iterable[Zone]") -> bool:
        """Look for people, pets and vehicles only in these parts of the
        picture; in all of it when there are none.

        The detection types live in the same object on the camera, so it is
        read first and written back with only the zones changed; a camera that
        does not answer is not written to.
        """
        wanted = checked_zones(zones)
        roi = first_roi(await self._query_awake("getRoiHuman", first_answer=True))
        if roi is None:
            _LOGGER.warning(
                "detection zones: %s did not report its settings; not writing",
                self.device_id,
            )
            return False
        payload = {**roi, "position": positions_from_zones(wanted)}
        if wanted:
            payload["publicZone"] = 1
        return await self.async_trigger_device_action("setRoiHuman", {"roi": [payload]})

    async def async_set_battery_mode(self, mode: str) -> bool:
        """``custom``, ``saver`` or ``standard`` (A001513): see
        :data:`~aidot_cameras.camera.models.BATTERY_MODES`."""
        codes = {name: code for code, name in BATTERY_MODES.items()}
        if mode not in codes:
            raise ValueError(f"unknown battery mode {mode!r}; one of {sorted(codes)}")
        return await self.async_set_device_attribute("batteryMode", codes[mode])

    async def async_set_clip_length(self, seconds: int) -> bool:
        """How long a battery camera records a person or other detection, 10 to
        60 s. Plain motion is always 15 s, and ``saver`` and ``standard`` go
        back to 60. The camera checks nothing, so the limits are ours."""
        if not CLIP_LENGTH_MIN <= seconds <= CLIP_LENGTH_MAX:
            raise ValueError(f"clip length {seconds!r} is outside 10 to 60 s")
        return await self.async_set_device_attribute("videoRecordDuration", seconds)

    async def async_set_clip_pause(self, seconds: int) -> bool:
        """How long a battery camera waits after an event before the next, 0 to
        300 s; as for :meth:`async_set_clip_length`."""
        if not 0 <= seconds <= CLIP_PAUSE_MAX:
            raise ValueError(f"clip pause {seconds!r} is outside 0 to 300 s")
        return await self.async_set_device_attribute("videoRecordInterval", seconds)

    async def async_set_card_recording(self, what: str) -> bool:
        """Record ``events`` on the SD card, or ``continuous``: all day in files
        of 60 s, and then no events. Not on a battery camera, which would only
        record what little time it is awake."""
        codes = {name: code for code, name in CARD_RECORDING.items()}
        if what not in codes:
            raise ValueError(f"unknown card recording {what!r}; one of {sorted(codes)}")
        if self.is_battery_camera and what == "continuous":
            raise ValueError("a battery camera cannot record continuously")
        return await self.async_set_device_attribute("SdcardRecord_Type", codes[what])

    #: The siren's automatic trigger.  ``autoAlarm`` is the master; the other
    #: two say what sets it off.  Probed 2026-09-07: NOT a mirror of anything
    #: else we expose -- on an A000088 ``motionDetection`` read 0 while the
    #: camera's own motion-detection setting read True, and on an A001064
    #: ``humanDetect`` read 0 while ``getRoiHuman``'s read 1.
    AUTO_ALARM_KEYS = ("autoAlarm", "motionDetection", "humanDetect")

    async def async_get_auto_alarm(self) -> "Optional[dict]":
        """Siren auto-trigger settings as ``{key: bool}``.

        ``None`` means the camera did not answer -- unknown, NOT all-off.
        Reporting an unanswered camera as three disarmed switches would claim a
        state it never gave, and this is the setting that decides whether a
        siren goes off in someone's house.
        """
        out = await self.async_query_device_action("getAutoAlarm")
        if not isinstance(out, list) or not out or not isinstance(out[0], dict):
            return None
        return {k: bool(v) for k, v in out[0].items()}

    async def async_set_auto_alarm(self, key: str, enabled: bool) -> bool:
        """Arm or disarm the siren's automatic trigger, or one of its causes.

        Read-modify-write against the camera's own object.  That matters more
        here than anywhere else: rebuilding the payload from our own key list
        could arm ``autoAlarm`` as a side effect of changing a trigger, which
        would make a camera start sounding a siren nobody asked it to.
        """
        out = await self._query_awake("getAutoAlarm")
        if not isinstance(out, list) or not out or not isinstance(out[0], dict):
            _LOGGER.warning(
                "auto alarm: %s did not report its settings; not writing",
                self.device_id,
            )
            return False
        current = out[0]
        if key not in current:
            _LOGGER.warning("auto alarm: %s does not report %r", self.device_id, key)
            return False
        payload = dict(current)
        payload[key] = 1 if enabled else 0
        return await self.async_trigger_device_action("setAutoAlarm", [payload])

    async def async_get_wifi_info(self) -> "Optional[dict]":
        """``{"ssid": str, "rssi": int}`` for the camera's own WiFi link.

        The camera answers ``WifiBaseInfo`` with a positional list whose first
        two entries are the SSID and signal strength. Only those two are named
        here -- the third is an integer that looks like an encoded address, and
        naming a field we have not confirmed is how a guess becomes a fact.
        """
        out = await self.async_query_device_action("WifiBaseInfo")
        if not isinstance(out, list) or not out:
            return None
        info: dict = {"ssid": out[0] if isinstance(out[0], str) else None}
        if len(out) > 1 and isinstance(out[1], (int, float)):
            info["rssi"] = int(out[1])
        return info

    async def async_get_sd_card_info(self) -> "Optional[dict]":
        """``{"present", "state", "total", "used", "raw"}`` of the card.

        ``SDcardBaseInfo`` answers positionally: ``[False, 0, 0, 0, 0]`` with no
        card, ``[True, 29838, 28848, 3, ...]`` on a nearly-full one.

        ``state`` is one of ``models.SD_CARD_STATES`` ("ok", "none",
        "needs_format", "incompatible"), or None when the camera sent no state
        or one that is not known. ``present`` is False only for an empty slot:
        a card that needs formatting is there. The codes were read in the
        vendor's app and the A001513 firmware; "needs_format" and "incompatible"
        have not been seen from a camera yet.

        The fourth value was almost called "free" -- but 29838 - 28848 is 990,
        not 3, so it is not a remainder; 28848/29838 is 96.7%, which makes 3
        look like a percentage. "Looks like" is not confirmation, so it stays
        unnamed in ``raw`` rather than shipping a field that reports 3 MB free
        on a 30 GB card.

        Units for ``total`` and ``used`` are unconfirmed too (MB is plausible
        at these magnitudes), so the numbers are passed through exactly as the
        camera reports them rather than converted.
        """
        out = await self.async_query_device_action("SDcardBaseInfo")
        if not isinstance(out, list) or not out:
            return None

        def _n(i):
            return (
                int(out[i])
                if len(out) > i and isinstance(out[i], (int, float))
                else None
            )

        _, code = _card_reading({"SDcardBaseInfo": out})
        state = _card_state(bool(out[0]), code)
        return {
            "present": _card_present(bool(out[0]), state),
            "state": state,
            "total": _n(1),
            "used": _n(2),
            "raw": list(out),
        }

    async def async_reboot(self) -> bool:
        """Ask the camera to reboot. True means the request was SENT.

        The vendor app's camera settings page does exactly this -- its H5
        bundle calls ``devActionReq({action: "RebootFunc", in: []})`` -- and
        ``RebootFunc`` also appears in the native ``NewLivePresenter``. It is
        the same ``devActionReq`` transport the siren already uses.

        Two deliberate choices:

        * **No ack is awaited.** A reboot succeeds by taking the camera off the
          network, so a camera that reboots before answering would otherwise be
          reported as a failure. The app passes no timeout for this action
          either, unlike the reads beside it. So this reports "requested", and
          the caller must not read it as "rebooted".
        * **Refused when the cloud says the camera is offline.** The app only
          renders its reboot button when the device is reachable
          (``isCanUseStatus``), and a wake-then-reboot on a sleeping battery
          camera is not something to fire blind.

        The camera is gone for about a minute afterwards (the app's own wording
        is "The device Needs a minute to reboot"), during which a viewer sees a
        session that connects and delivers nothing.
        """
        if _cloud_reports_offline(self):
            _LOGGER.warning(
                "reboot refused for %s: the cloud reports it offline", self.device_id
            )
            return False
        _LOGGER.info("reboot requested for %s", self.device_id)
        return await self.async_trigger_device_action(
            "RebootFunc", [], expect_ack=False
        )

    async def async_get_firmware_info(
        self, *, timeout: float = 8.0
    ) -> "Optional[FirmwareInfo]":
        """Ask whether a newer firmware exists. Read-only; installs nothing.

        The request the vendor app sends on entering a camera's live page
        (``NewLivePresenter``): ``getVerListReq`` on the ``ota`` service,

          Topic:   iot/v1/s/{userId}/ota/getVerListReq
          Payload: {"method": "getVerListReq", "devId": ..., "service": "ota",
                    "payload": {"devId", "productId", "homeId", "devType": "IPC"}}

        with ``srcAddr``, ``seq`` and ``tst`` stamped on by the app's MQTT
        layer. The reply is matched on ``seq``, as the app matches it, and read
        as the app reads it: ``payload.verList[0]`` with ``newVersion`` and
        ``oldVersion``.

        Returns a :class:`FirmwareInfo`, or ``None`` when nothing usable came
        back. ``None`` means UNKNOWN, never "up to date". It returns as soon as
        the reply arrives; ``timeout`` is how long to wait for one.

        The cloud's ``ota`` service answers by itself, on
        ``iot/v1/c/{userId}/ota/getVerListResp``; the camera is not involved.
        Measured 2026-11-14: a battery camera that was offline with no session
        open was answered like any other, so the request is sent whatever the
        camera's state. A camera that is up to date gets one entry whose two
        versions are equal.
        """
        user_id = self.user_id
        device_id = self.device_id
        raw = getattr(self, "_raw_device", None)
        raw = raw if isinstance(raw, dict) else {}
        seq = _ap_seq()
        request = json.dumps(
            {
                "method": "getVerListReq",
                "devId": device_id,
                "service": "ota",
                "srcAddr": f"0.{user_id}",
                "seq": seq,
                "tst": int(time.time() * 1000),
                "payload": {
                    "devId": device_id,
                    "productId": str(raw.get("productId") or ""),
                    # The device record names its house ``houseId`` (the
                    # upstream client's DeviceInformation). The cloud answers
                    # without it, so a record that lacks it sends "".
                    "homeId": str(raw.get("houseId") or ""),
                    "devType": "IPC",
                },
            }
        )

        # The seq IS a filter here. The connection carries the whole account,
        # the reply is not known to name its camera anywhere else, and the app
        # itself finds this reply by seq alone.
        def _our_reply(body: Any) -> "Optional[dict]":
            try:
                msg = json.loads(body)
            except Exception:
                return None
            if not isinstance(msg, dict) or msg.get("seq") != seq:
                return None
            if msg.get("method") == "getVerListReq":
                return None  # our own request, should the broker hand it back
            return msg

        messages, status = await self._persistent_request(
            [(f"iot/v1/s/{user_id}/ota/getVerListReq", request)],
            [f"iot/v1/c/{user_id}/#", f"iot/v1/cb/{user_id}/#"],
            timeout,
            # One reply per request: stop collecting when it is in.
            until=lambda _topic, body: _our_reply(body) is not None,
        )
        if status.get("error"):
            _LOGGER.debug(
                "getVerListReq: MQTT failed for %s (%s)", device_id, status.get("error")
            )
        answered = False
        for _topic, body in messages:
            msg = _our_reply(body)
            if msg is None:
                continue
            answered = True
            info = parse_firmware_version_list(msg)
            if info is not None:
                return info
        _LOGGER.debug(
            "getVerListReq: %s for %s (%d messages seen)",
            "a reply without a usable version list" if answered else "no reply",
            device_id,
            len(messages),
        )
        return None

    async def async_set_night_vision(self, mode: str) -> bool:
        """mode: 'auto', 'on' (always the night picture), 'off' (always day) or,
        on a camera with ``has_color_night_vision``, 'color'."""
        if mode.lower() == "color" and not self.has_color_night_vision:
            raise ValueError("this model has no colour night vision")
        value = {name: n for n, name in NIGHT_VISION_NAMES.items()}.get(mode.lower())
        if value is None:
            raise ValueError(
                f"Invalid night vision mode: {mode!r}. Expected 'auto', 'on', or 'off'."
            )
        return await self.async_set_device_attribute("nightVisionMode", value)

    async def async_set_ptz_tracking(self, enabled: bool) -> bool:
        """Enable or disable PTZ motion auto-tracking."""
        return await self.async_set_device_attribute(
            "trackingMode", 1 if enabled else 0
        )

    async def async_set_motion_sensitivity(self, level: int) -> bool:
        """Set motion detection sensitivity.

        level: 1 (lowest) - 5 (highest).
        Attribute: MotionDetection_Sen (observed value '2' on A000088).
        """
        return await self.async_set_device_attribute(
            "MotionDetection_Sen", max(1, min(5, int(level)))
        )

    async def async_set_ir_light(self, enabled: bool) -> bool:
        """Control the IR illumination LEDs independently of night-vision mode.

        Attribute: nightVisionIRLight (0=off, 1=on).
        Note: nightVisionMode still controls the IR cut filter / B&W switch.

        **This does not take on the A000088.** Measured 2026-08-14 by read-back
        over the local control channel on both A000088 units on the reference
        fleet: the write is acknowledged and the attribute keeps its previous
        value. That is ordinary for this firmware - eight of fourteen
        attributes probed the same day behaved the same way - and it is why the
        reference integration offers no IR-light switch. No model has been
        found where a read-back confirms it. The call is kept because the
        attribute is real and another model may honour it; do not assume a
        `True` return means the camera changed anything.
        """
        return await self.async_set_device_attribute(
            "nightVisionIRLight", 1 if enabled else 0
        )

    async def async_ptz_move(
        self,
        direction: str,
        speed: int = 4,
        preset: int = 0,
    ) -> bool:
        """Send a PTZ pan/tilt/zoom command.

        direction: "left"|"right"|"stop" move an A001064, one step of the same
                   size for each call (:meth:`async_ptz_hold` pans on). Its
                   firmware (V3.05.25) ignores the others: up, down, the
                   diagonals, goto, set_point and zoom.
        speed, preset: sent as the app does, and ignored by that firmware

        Source: KVSWebRTCChannel.ptzControl (KVSWebRTCChannel.smali:14177) ->
        sendCtrl(0x1001 = 4097, SMsgAVIoctrlPtzCmd.parseContent(...)) at :14201
        Payload: [direction_code, speed, preset, 0, 0, 0, 0, 0]

        Direction codes (AVIOCTRLDEFs.java):
          STOP=0, UP=1, DOWN=2, LEFT=3, RIGHT=6
          LEFT_UP=4, LEFT_DOWN=5, RIGHT_UP=7, RIGHT_DOWN=8
          GOTO_POINT=12, SET_POINT=10, ZOOM_IN=23, ZOOM_OUT=24
        """
        code = _PTZ_DIR_CODES.get(direction.lower())
        if code is None:
            _LOGGER.error("async_ptz_move: unknown direction %r", direction)
            return False

        # A True return means the frame reached the channel, not that the camera
        # moved - there is no ack and no position feedback. That caveat stands,
        # but PTZ itself WORKS: measured 2026-08-15 on the reference A001064 at
        # speeds 4 and 200, mean frame difference 25.2 and 38.6 across a 5 s pan
        # against a no-command control of 2.6 on the same session and timings.
        #
        # Two earlier readings called it inert and both were instrument
        # failures: the camera-proxy still is cached (byte-identical across
        # presses) and short repeated go2rtc pulls return near-identical
        # keyframes. Compare frames from WITHIN one session recording, and
        # always run the no-command control - without it, "the picture changed"
        # and "twenty seconds passed" are the same measurement.
        payload = bytes([code, min(255, max(0, speed)), preset, 0, 0, 0, 0, 0])
        # Any command, and a stop above all, ends a hold that is still running:
        # its next repeat would turn the camera on again.
        self._ptz_hold = None
        session = self._control_session()
        if session is None:
            _LOGGER.warning("async_ptz_move: no active stream session")
            return False
        ok = session._avio_cmd(IOTYPE_USER_IPCAM_PTZ_COMMAND, payload)
        _LOGGER.debug(
            "PTZ %s (code=%d speed=%d preset=%d) -> %s",
            direction,
            code,
            speed,
            preset,
            "sent" if ok else "no channel yet",
        )
        return ok

    #: The hold that is running, if one is (async_ptz_hold).
    _ptz_hold: Optional[object] = None

    async def async_ptz_hold(self, direction: str, seconds: float) -> bool:
        """Pan left or right for ``seconds`` (at most 30), as the app does while
        its button is held.

        A start code, the direction again every 0.2 s, then a stop. The camera
        goes on only while the direction keeps coming, for up to a second, so a
        lost stop cannot leave it turning. Ends early when another PTZ command
        is given meanwhile. False when nothing could be sent.
        """
        if direction not in ("left", "right"):
            raise ValueError(f"cannot hold {direction!r}: 'left' or 'right'")
        session = self._control_session()
        if session is None:
            _LOGGER.warning("async_ptz_hold: no active stream session")
            return False

        def _send(code: int) -> bool:
            return bool(
                session._avio_cmd(
                    IOTYPE_USER_IPCAM_PTZ_COMMAND, bytes([code, 4, 0, 0, 0, 0, 0, 0])
                )
            )

        self._ptz_hold = mine = object()
        if not _send(_PTZ_HOLD_START):
            return False
        try:
            for _ in range(max(1, round(min(30.0, seconds) / _PTZ_HOLD_REPEAT_S))):
                _send(_PTZ_DIR_CODES[direction])
                await asyncio.sleep(_PTZ_HOLD_REPEAT_S)
                if self._ptz_hold is not mine:
                    break
        finally:
            # What took over from this hold has the camera now.
            if self._ptz_hold is mine:
                self._ptz_hold = None
                _send(_PTZ_DIR_CODES["stop"])
        return True

    async def async_ptz_stop(self) -> bool:
        """Send PTZ stop command (direction_code=0, speed=0)."""
        return await self.async_ptz_move("stop", speed=0)

    def _control_session(self):
        """The session a control rides; see :func:`control_session`."""
        return control_session(self)

    def _note_direct_session(self, session) -> None:
        """Record the session the public open returned, and give it the
        remembered resolution, as the serve loop gives its own."""
        self._direct_session = session
        self._apply_pending_resolution()

    def _quality_would_stop_the_picture(self, session) -> bool:
        """Whether the quality command must not go to ``session``, or, with
        none running, to the kind of session that opens next."""
        if model_profile_of(self).quality_on_sub_stream:
            return False
        if session is None:
            return not main_stream_on(self)
        client_class = getattr(session, "client_class", SUB_STREAM_CLIENT_CLASS)
        return not gets_main_stream(client_class)

    async def async_set_resolution(self, quality: str) -> bool:
        """Switch the live-stream resolution.

        quality: "hd" (AVIOCTRL_QUALITY_MAX) or "sd" (AVIOCTRL_QUALITY_MIDDLE),
        mirroring the official app's HD/SD toggle.  Rides the active stream
        session (SETSTREAMCTRL=800), so the camera must be streaming.

        The choice is REMEMBERED and re-sent whenever a session next starts.
        Without that it was simply dropped when nothing was streaming - and
        since a camera is idle far more often than not, the usual outcome of
        changing this was nothing at all, while the caller was told the setting
        had been applied. Nothing else re-sent it, so "it will apply on the next
        session" was not true of any code path.

        **On an ordinary live view it does not change the picture.** The
        stream a viewer gets is decided by the client class in our peer id
        (camera/live_view.py): ours is class 2, which is on the H.264 sub stream
        whatever the quality says. Measured before that was known, on an
        A001064 on 2026-08-23: sd 0.885 against 0.863 for sending nothing,
        where a working SD is about 2:1. The camera acks it every time. What
        the command sets there is the level of the main stream, for everybody
        watching it, the app included. On a full-resolution view
        (``sdes_main_stream``) it should act; not tried.

        **Refused on an ordinary live view of an A001513**, with a warning and
        False, and not remembered: there "hd" moves the viewer to the main
        stream, H.265, which such a view cannot be sent, so the picture would
        stop (``ModelProfile.quality_on_sub_stream``; read in the firmware).

        Source: KVSWebRTCChannel.setResolution (KVSWebRTCChannel.smali:15295) ->
        sendCtrl(0x320 = 800, SetStreamCtrlReq.parseContent(0, quality)) at :15314.
        Payload <IB3x> = channel(0) + quality byte + 3 reserved.
        The app has three settings, not two: Auto, SD and HD, which
        `NewLivePresenter.setDefaultResolution` maps from the persistent
        `props.StreamType` property to quality 16, 5 and 1; this library offers
        all three as "hd", "sd" and "auto". `StreamType` is the camera's own
        record of the last value it was sent (measured 2026-11-09 on an
        A000088: hd -> "0", sd -> "1", auto -> "2", kept across sessions), which
        the app reads back for its label; writing the property directly is
        what is acked and ignored. Fresh sessions under each of the three
        encoded the same (about 335 kbps, 16 fps, from outside the network).
        """
        q = _STREAM_QUALITY.get(quality.lower())
        if q is None:
            _LOGGER.error("async_set_resolution: unknown quality %r", quality)
            return False
        session = self._control_session()
        if self._quality_would_stop_the_picture(session):
            _LOGGER.warning(
                "camera %s: resolution %s not sent: on this model it would stop the"
                " picture of an ordinary live view. sdes_main_stream asks for the"
                " full resolution",
                getattr(self, "device_id", "?"),
                quality,
            )
            return False
        self._desired_quality = quality.lower()
        payload = struct.pack("<IB3x", 0, q)
        if session is None:
            _LOGGER.info(
                "resolution %s remembered; the camera is not streaming, so it "
                "will be applied when a session next starts",
                quality,
            )
            return True
        # Ask, and read what comes back.  The camera acks with 801 in
        # 0.01-0.19s and reports the new value through GETSTREAMCTRL afterwards
        # (where it implements 802), so the command is genuinely accepted - it
        # simply does not change the encode of the sub stream we are sent.
        #
        # Settled 2026-08-07 across both transports and every value the enum
        # defines, not just hd/sd: an A001064 was swept over all six
        # AVIOCTRL_QUALITY values, each followed by a session that sent nothing
        # to catch a setting that applies only to the NEXT session. Twelve
        # sessions, twelve times h264 1280x720, no dimension change in any of
        # them. Four of those values had never been sent to any camera here.
        # See docs/APP-PARITY-STATUS.md for the table.
        #
        # The RETURN value deliberately still means "the command went out". An
        # A001064 answers SPEAKERSTART but does not implement GETSTREAMCTRL at
        # all, so how much a given firmware answers is model-dependent, and
        # turning silence into a failure would break this call on exactly the
        # quieter cameras. Reading the reply is what we could not do before; it
        # makes a refusal visible instead of indistinguishable from success.
        reply = await session.async_avio_request(
            IOTYPE_USER_IPCAM_SETSTREAMCTRL_REQ,
            payload,
            response_cmd=IOTYPE_USER_IPCAM_SETSTREAMCTRL_RESP,
            timeout=_SETSTREAMCTRL_ACK_S,
        )
        if reply is None:
            _LOGGER.debug(
                "set resolution %s (quality=%d): sent, no ack within %.1fs",
                quality,
                q,
                _SETSTREAMCTRL_ACK_S,
            )
        else:
            _LOGGER.debug(
                "set resolution %s (quality=%d): camera acked %d payload=%s",
                quality,
                q,
                reply.command,
                reply.payload.hex() or "<empty>",
            )
        return True

    def _apply_pending_resolution(self) -> None:
        """Re-send the remembered resolution now that a session exists.

        Called when a stream session becomes active. Best-effort and silent on
        failure: a stream that is up matters more than a quality preference, so
        this must never be able to disturb it.
        """
        quality = getattr(self, "_desired_quality", None)
        if not quality:
            return
        q = _STREAM_QUALITY.get(quality)
        session = self._control_session()
        if q is None or session is None:
            return
        if self._quality_would_stop_the_picture(session):
            _LOGGER.debug(
                "remembered resolution %s not sent: an ordinary view of this model"
                " would lose its picture",
                quality,
            )
            return
        # Once per session: the public open applies it as it records the
        # session, and the serve loops apply it again when they prepare the
        # same session; the second must not send the command twice.
        if getattr(self, "_resolution_applied_to", None) is session:
            return
        try:
            if session._avio_cmd(
                IOTYPE_USER_IPCAM_SETSTREAMCTRL_REQ, struct.pack("<IB3x", 0, q)
            ):
                # Latched only once the command left: a channel not yet up
                # gets it again at the next prepare.
                self._resolution_applied_to = session
                _LOGGER.debug("re-applied remembered resolution %s", quality)
        except Exception:
            _LOGGER.debug("could not re-apply resolution %s", quality, exc_info=True)
