"""Unit tests for the BLE-mesh hub relay (no hub or mesh device required)."""

import asyncio
import json
import os
import struct
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

from aidot_cameras.ble_gateway import (
    BleMeshError,
    BleMeshGatewayClient,
    BleMeshHubSession,
    _pack_rgbw,
    _unpack_rgbw,
    mesh_light_records,
    find_ble_mesh_hubs,
    get_hub_session,
    hub_id_of,
    is_ble_mesh_child,
)
from aidot_cameras import ble_gateway
from aidot_cameras.crypto import aes_decrypt, aes_encrypt


async def close_all_hub_sessions():
    sessions = list(ble_gateway._HUB_SESSIONS.values())
    ble_gateway._HUB_SESSIONS.clear()
    for session in sessions:
        await session.async_close()


def _dialled_is(monkeypatch, hub):
    """Whatever address is dialled, ``hub`` answers."""

    async def fake_open_connection(host, port):
        return hub, hub

    monkeypatch.setattr(
        "aidot_cameras.ble_gateway.asyncio.open_connection", fake_open_connection
    )


HUB = {
    "id": "hub1",
    "type": "BleMesh_Hub",
    "modelId": "LK.Mini_hub.A000026",
    "aesKey": ["h" * 16],
    "password": "hubpw",
    "properties": {"ipAddress": "192.0.2.20"},
}

CHILD = {
    "id": "bulb1",
    "type": "light",
    "modelId": "LK.light.A001497",
    "mac": "aa:bb:cc:dd:ee:ff",
    "name": "Mesh Bulb",
    "online": True,
    "directGateway": "hub1",
    "password": "bulbpw",
    "bleMeshDeviceKey": "deadbeef",
    "properties": {"OnOff": "1", "Dimming": "40", "CCT": "3000", "RGBW": "0"},
}

KEY = bytes(("h" * 16).encode())


# --------------------------------------------------------------------------- #
# Cloud-record predicates
# --------------------------------------------------------------------------- #


def test_find_ble_mesh_hubs_picks_only_ble_hubs():
    zigbee = {"id": "zb", "type": "Mini_hub"}
    hubs = find_ble_mesh_hubs([HUB, CHILD, zigbee])
    assert set(hubs) == {"hub1"}


def test_hub_id_of_reads_either_field_and_ignores_self_reference():
    assert hub_id_of(CHILD) == "hub1"
    assert hub_id_of({"id": "x", "parentId": "hub1"}) == "hub1"
    # A direct device points directId/parentId at itself or leaves them empty.
    assert hub_id_of({"id": "x", "directGateway": "", "parentId": ""}) == ""
    assert hub_id_of({"id": "x", "parentId": "x"}) == ""


def test_is_ble_mesh_child_requires_hub_and_mesh_addressing():
    hubs = find_ble_mesh_hubs([HUB])
    assert is_ble_mesh_child(CHILD, hubs) is True
    # Pointing at a hub is not enough on its own: Zigbee children and mere
    # house-mates do that too, and a mesh client for one controls nothing.
    no_mesh = dict(CHILD)
    no_mesh.pop("bleMeshDeviceKey")
    assert is_ble_mesh_child(no_mesh, hubs) is False
    # bleMeshAddr is accepted as the alternative corroboration.
    alt = {**no_mesh, "bleMeshAddr": "32699"}
    assert is_ble_mesh_child(alt, hubs) is True
    # Unknown hub id.
    assert is_ble_mesh_child({**CHILD, "directGateway": "nope"}, hubs) is False


def test_a_mesh_access_flag_marks_a_child_of_a_known_hub():
    hubs = find_ble_mesh_hubs([HUB])
    flagged = {"id": "s1", "type": "light", "directGateway": "hub1", "accessFlag": 4}
    assert is_ble_mesh_child(flagged, hubs) is True
    assert is_ble_mesh_child({**flagged, "accessFlag": 8}, hubs) is True
    # 32 is a device that talks for itself; with no mesh addressing it is not one.
    assert is_ble_mesh_child({**flagged, "accessFlag": 32}, hubs) is False
    # The flag without a known hub is not enough either.
    assert is_ble_mesh_child({**flagged, "directGateway": ""}, hubs) is False


def test_direct_wifi_light_is_not_a_mesh_child():
    hubs = find_ble_mesh_hubs([HUB])
    direct = {"id": "w1", "type": "light", "directGateway": "", "directId": "w1"}
    assert is_ble_mesh_child(direct, hubs) is False


# --------------------------------------------------------------------------- #
# RGBW packing
# --------------------------------------------------------------------------- #


def test_rgbw_round_trips_through_signed_packing():
    for rgbw in [
        (0, 0, 0, 0),
        (255, 255, 255, 255),
        (255, 128, 0, 64),
        (12, 34, 56, 78),
    ]:
        assert _unpack_rgbw(_pack_rgbw(rgbw)) == rgbw


def test_rgbw_unpacks_negative_cloud_values():
    # Any colour with red > 0x7F arrives as a negative signed int.
    packed = _pack_rgbw((255, 0, 0, 0))
    assert packed < 0
    assert _unpack_rgbw(packed) == (255, 0, 0, 0)


# --------------------------------------------------------------------------- #
# Client construction
# --------------------------------------------------------------------------- #


def test_client_derives_hub_credentials_and_capabilities():
    c = BleMeshGatewayClient(CHILD, HUB, "user1")
    assert c.device_id == "bulb1"
    assert c._hub_ip == "192.0.2.20"
    assert len(c._key) == 16 and c._key.startswith(b"h" * 16)
    assert c.info.enable_rgbw and c.info.enable_cct
    assert (c.info.cct_min, c.info.cct_max) == (2700, 6500)


def test_client_seeds_status_from_cloud_properties():
    c = BleMeshGatewayClient(CHILD, HUB, "user1")
    assert c.status.on is True
    assert c.status.dimming == round(40 * 255 / 100)
    assert c.status.cct == 3000


@pytest.mark.parametrize(
    "hub_patch",
    [
        {"aesKey": []},
        {"properties": {}},
        {"id": ""},
    ],
)
def test_client_refuses_unusable_hub_record(hub_patch):
    with pytest.raises(BleMeshError):
        BleMeshGatewayClient(CHILD, {**HUB, **hub_patch}, "user1")


# --------------------------------------------------------------------------- #
# Wire format (fake hub over an in-memory stream)
# --------------------------------------------------------------------------- #


class _FakeHub:
    """Records frames written to it and replies with canned responses.

    A read waits for the next frame, as a socket does; ``dies_when_silent``
    ends the connection at the first request it has no answer for.
    """

    def __init__(self, responses, dies_when_silent=False):
        self._responses = list(responses)
        self._dies_when_silent = dies_when_silent
        self.sent = []
        self.pings = 0
        self.mute = False  # powered off: the connection stays, nothing answers
        self._pending = b""
        self._closed = False
        self._more = asyncio.Event()

    def push(self, frame):
        """A frame the hub sends by itself."""
        enc = aes_encrypt(json.dumps(frame).encode(), KEY)
        self._pending += struct.pack(">Hhi", 0x1EED, 1, len(enc)) + enc
        self._more.set()

    # -- StreamWriter surface -- #
    def write(self, data):
        while data:
            size = struct.unpack(">HHI", data[:8])[2]
            self._write_one(data[: 8 + size])
            data = data[8 + size :]

    def _write_one(self, data):
        magic, mtype, size = struct.unpack(">HHI", data[:8])
        assert magic == 0x1EED
        body = data[8 : 8 + size]
        request = json.loads(aes_decrypt(body, KEY))
        if mtype == 2:
            self.pings += 1
            if self.mute:
                return
            self.push({"service": "test", "method": "pingresp", "ack": {"code": 200}})
            return
        self.sent.append(request)
        if self.mute:
            return
        if self._responses:
            # One entry answers one request; a list is several frames in order.
            # A frame without a seq of its own answers this request.
            entry = self._responses.pop(0)
            for frame in entry if isinstance(entry, list) else [entry]:
                if frame.pop("_unsolicited", False) is False:
                    frame.setdefault("seq", request.get("seq"))
                self.push(frame)
        elif self._dies_when_silent:
            self.close()

    async def drain(self):
        return None

    def is_closing(self):
        return self._closed

    def close(self):
        self._closed = True
        self._more.set()

    async def wait_closed(self):
        return None

    # -- StreamReader surface -- #
    async def readexactly(self, n):
        while len(self._pending) < n:
            if self._closed:
                raise asyncio.IncompleteReadError(self._pending, n)
            self._more.clear()
            await self._more.wait()
        chunk, self._pending = self._pending[:n], self._pending[n:]
        return chunk


def _login_ok():
    return {"method": "loginResp", "ack": {"code": 200}, "payload": {"ascNumber": 7}}


def _set_ok():
    return {"method": "setDevAttrResp", "ack": {"code": 200}}


async def _session_with(monkeypatch, responses):
    hub = _FakeHub(responses)

    async def fake_open_connection(host, port):
        assert port == 10000
        return hub, hub

    monkeypatch.setattr(
        "aidot_cameras.ble_gateway.asyncio.open_connection", fake_open_connection
    )
    session = BleMeshHubSession("hub1", "192.0.2.20", KEY, "user1", "hubpw")
    return session, hub


def test_relay_command_is_addressed_to_child_via_hub(monkeypatch):
    async def run():
        session, hub = await _session_with(monkeypatch, [_login_ok(), _set_ok()])
        assert (
            await session.async_send_attributes("bulb1", {"OnOff": 1}, "bulbpw") is True
        )
        return hub.sent

    sent = asyncio.run(run())
    login, cmd = sent
    assert login["method"] == "loginReq"
    assert login["deviceId"] == "hub1"  # login is to the hub itself

    assert cmd["method"] == "setDevAttrReq"
    # The frame is addressed to the session's device, the hub, as the app's
    # TCP session does for every message it sends...
    assert cmd["deviceId"] == "hub1"
    payload = cmd["payload"]
    assert payload["devId"] == "bulb1"  # ...and the payload names the child
    assert payload["parentId"] == "hub1"
    assert payload["password"] == "bulbpw"  # the child's own, not the hub's
    # The app sends no channel on the hub route.
    assert "channel" not in payload
    assert payload["attr"] == {"OnOff": 1}
    # ascNumber continues from the login response rather than restarting at 1.
    assert payload["ascNumber"] == 8


def test_second_command_reuses_one_login(monkeypatch):
    async def run():
        session, hub = await _session_with(
            monkeypatch, [_login_ok(), _set_ok(), _set_ok()]
        )
        await session.async_send_attributes("bulb1", {"OnOff": 1})
        await session.async_send_attributes("bulb1", {"Dimming": 50})
        return hub.sent

    sent = asyncio.run(run())
    assert [m["method"] for m in sent] == [
        "loginReq",
        "setDevAttrReq",
        "setDevAttrReq",
    ]
    # ascNumber advances per command on the shared session.
    assert sent[1]["payload"]["ascNumber"] == 8
    assert sent[2]["payload"]["ascNumber"] == 9


def test_login_rejection_raises_rather_than_reporting_success(monkeypatch):
    async def run():
        session, _ = await _session_with(
            monkeypatch,
            [{"method": "loginResp", "ack": {"code": 401}}],
        )
        await session.async_send_attributes("bulb1", {"OnOff": 1})

    with pytest.raises(BleMeshError):
        asyncio.run(run())


def test_dropped_connection_is_retried(monkeypatch):
    monkeypatch.setattr("aidot_cameras.ble_gateway._BACKOFF_S", 0)
    attempts = []

    async def run():
        # First hub answers the login then dies before the ack; second works.
        dead = _FakeHub([_login_ok()], dies_when_silent=True)
        live = _FakeHub([_login_ok(), _set_ok()])
        hubs = [dead, live]

        async def fake_open_connection(host, port):
            hub = hubs[min(len(attempts), len(hubs) - 1)]
            attempts.append(hub)
            return hub, hub

        monkeypatch.setattr(
            "aidot_cameras.ble_gateway.asyncio.open_connection", fake_open_connection
        )
        session = BleMeshHubSession("hub1", "192.0.2.20", KEY, "user1", "hubpw")
        return await session.async_send_attributes("bulb1", {"OnOff": 1})

    assert asyncio.run(run()) is True
    assert len(attempts) == 2


# --------------------------------------------------------------------------- #
# Optimistic status
# --------------------------------------------------------------------------- #


def test_status_advances_only_on_ack(monkeypatch):
    async def run():
        client = BleMeshGatewayClient(CHILD, HUB, "user1")
        client.status.on = False
        seen = []
        client.on_status_update = seen.append

        hub = _FakeHub([_login_ok(), {"method": "setDevAttrResp"}])

        _dialled_is(monkeypatch, hub)
        await close_all_hub_sessions()
        ok = await client.async_turn_on()
        await close_all_hub_sessions()
        return ok, client.status.on, seen

    ok, is_on, seen = asyncio.run(run())
    assert ok is True and is_on is True and len(seen) == 1


def test_status_unchanged_when_hub_does_not_ack(monkeypatch):
    async def run():
        client = BleMeshGatewayClient(CHILD, HUB, "user1")
        client.status.on = False
        # An error response is a reply, but not an ack of the set.
        hub = _FakeHub([_login_ok(), {"method": "errorResp"}])

        _dialled_is(monkeypatch, hub)
        await close_all_hub_sessions()
        # Raised, as upstream's light client does: its callers read no result.
        with pytest.raises(BleMeshError, match="did not accept"):
            await client.async_turn_on()
        await close_all_hub_sessions()
        return client.status.on

    assert asyncio.run(run()) is False


def test_twenty_lights_behind_a_dead_hub_wait_for_it_once(monkeypatch):
    async def run():
        dialled = []

        async def fake_open_connection(host, port):
            dialled.append(host)
            raise OSError("no route to host")

        monkeypatch.setattr(
            "aidot_cameras.ble_gateway.asyncio.open_connection", fake_open_connection
        )
        session = BleMeshHubSession("hub1", "192.0.2.20", KEY, "user1", "hubpw")
        for _ in range(20):
            with pytest.raises(BleMeshError):
                await session.async_send_attributes("bulb1", {"OnOff": 1})
        once = len(dialled)
        # The next command after the pause dials again.
        session._unreachable_until = 0.0
        with pytest.raises(BleMeshError):
            await session.async_send_attributes("bulb1", {"OnOff": 1})
        return once, len(dialled)

    assert asyncio.run(run()) == (1, 2)


def test_the_colour_mode_follows_what_is_reported_alone():
    c = BleMeshGatewayClient(CHILD, HUB, "user1")
    assert c.status.active_color_mode is None  # a record has both registers
    c._on_hub_frame("bulb1", {"RGBW": -16777216})
    assert c.status.active_color_mode == "rgbw"
    c._on_hub_frame("bulb1", {"OnOff": 1, "RGBW": 255, "CCT": 3000})
    assert c.status.active_color_mode == "rgbw"  # both: no telling
    c._on_hub_frame("bulb1", {"RGBW": 0, "CCT": 3000})
    assert c.status.active_color_mode == "cct"  # a zero register is not showing
    c._on_hub_frame("bulb1", {"RGBW": -16777216})
    # A cloud record's change of one register says nothing of which is showing.
    c._said_at.clear()  # long enough ago
    c.update_status_from_device({**CHILD, "properties": {"CCT": "4000"}})
    assert (c.status.cct, c.status.active_color_mode) == (4000, "rgbw")
    c._on_hub_frame("bulb1", {"CCT": 3000})
    assert c.status.active_color_mode == "cct"


def test_a_light_that_reports_is_online_again():
    c = BleMeshGatewayClient({**CHILD, "online": False}, HUB, "user1")
    c._on_hub_frame("another", {"OnOff": 1})
    assert c.status.online is False
    c._on_hub_frame("bulb1", {"Battery_remaining": 40})
    assert c.status.online is True and c.status.battery == 40


def test_what_the_cloud_merely_repeats_does_not_undo_the_hub():
    record = {**CHILD, "properties": {"OnOff": "0", "Battery_remaining": "18"}}
    c = BleMeshGatewayClient(record, HUB, "user1")
    c._on_hub_frame("bulb1", {"OnOff": 1, "Battery_remaining": 13})
    c.update_status_from_device({**record, "firmwareVersion": "9.9"})
    assert (c.status.on, c.status.battery) == (True, 13)
    assert c.info.firmware_version == "9.9"
    # Something the cloud did learn (the light used from the app) is taken, but
    # not right after the hub's own word: it may have been written before that.
    learned = {**record, "properties": {"OnOff": "0", "Battery_remaining": "12"}}
    c.update_status_from_device(learned)
    assert (c.status.on, c.status.battery) == (True, 13)
    c._said_at.clear()  # long enough ago
    c.update_status_from_device(learned)
    assert (c.status.on, c.status.battery) == (True, 12)
    # A record with nothing in it is not what the next one is compared with.
    c.status.on = True
    c.update_status_from_device({**record, "properties": None})
    c.update_status_from_device(learned)
    assert c.status.on is True


def test_a_command_the_light_never_confirmed_gives_way_to_the_cloud():
    off = {**CHILD, "properties": {"OnOff": "0", "Battery_remaining": "18"}}

    async def acked(*_a, **_k):
        return True

    async def turned_on():
        c = BleMeshGatewayClient(off, HUB, "user1")
        c._hub_session().async_send_attributes = acked
        await c.async_turn_on()
        return c

    async def run():
        c = await turned_on()
        c.update_status_from_device(off)  # may be older than the command
        assert c.status.on is True
        c._on_hub_frame("bulb1", {"Battery_remaining": 17})  # confirms nothing
        c._said_at.clear()
        c.update_status_from_device(off)
        assert c.status.on is False

        c = await turned_on()
        c._on_hub_frame("bulb1", {"OnOff": 1})
        c._said_at.clear()
        c.update_status_from_device(off)
        assert c.status.on is True
        await close_all_hub_sessions()

    asyncio.run(run())


def test_a_frame_from_before_a_command_does_not_undo_it(monkeypatch):
    """Seen on an LK.A001831: asked for its state, it answered 20 s later, 40 ms
    after the hub had acked the next command."""
    monkeypatch.setattr("aidot_cameras.ble_gateway._CONFIRM_S", 0.05)
    answers = {"OnOff": 1, "Dimming": 30}
    asked = []

    async def acked(*_a, **_k):
        return True

    async def read(dev_id, name, password, unless):
        asked.append(name)
        return answers[name]

    async def run():
        off = {**CHILD, "properties": {"OnOff": "0", "Dimming": "90"}}
        c = BleMeshGatewayClient(off, HUB, "user1")
        session = c._hub_session()
        session.async_send_attributes, session.async_read = acked, read
        await c.async_turn_on()
        c._on_hub_frame("bulb1", {"OnOff": 0, "Battery_remaining": 40})
        assert (c.status.on, c.status.battery) == (True, 40)
        await c._check_task  # so it is asked
        assert (c.status.on, asked) == (True, ["OnOff"])

        await c.async_set_rgbw((255, 0, 0, 0))
        c._on_hub_frame("bulb1", {"OnOff": 1, "RGBW": 0xFF000000})  # unsigned
        assert c._commanded == {}

        # What the light answers when asked stands, whatever it was told.
        answers["OnOff"] = 0
        await c.async_turn_on()
        await c._check_task
        assert c.status.on is False

        # Each attribute for itself: a word on one confirms no other, and a
        # brightness command does not forget the colour sent just before it.
        asked.clear()
        answers.update(OnOff=1, RGBW=255)
        await c.async_set_rgbw((255, 0, 0, 0))
        await c.async_set_brightness(204)
        c._on_hub_frame("bulb1", {"OnOff": 1, "Dimming": 30, "RGBW": 255})
        assert (c.status.dimming, c.status.rgbw) == (204, (255, 0, 0, 0))
        await c._check_task
        assert asked == ["Dimming", "RGBW"]
        assert c.status.dimming == round(30 * 255 / 100)
        assert c.status.rgbw == (0, 0, 0, 255)

        # A white asked for after a colour: the colour is no longer waited for.
        await c.async_set_rgbw((255, 0, 0, 0))
        await c.async_set_cct(4000)
        assert set(c._commanded) == {"OnOff", "CCT"}
        # Nothing said is nothing learned.
        c._said_at.clear()
        c._on_hub_frame("bulb1", {"OnOff": ""})
        assert c._said_at == {} and "OnOff" in c._commanded
        await close_all_hub_sessions()

    asyncio.run(run())


def test_a_battery_report_does_not_stand_in_for_the_on_off_state(monkeypatch):
    monkeypatch.setattr("aidot_cameras.ble_gateway._CONFIRM_S", 0.05)
    asked = []

    async def acked(*_a, **_k):
        return True

    async def read(dev_id, name, password, unless):
        asked.append(name)
        return 0

    async def run():
        c = BleMeshGatewayClient(CHILD, HUB, "user1")
        session = c._hub_session()
        session.async_send_attributes, session.async_read = acked, read
        await c.async_turn_on()
        await asyncio.sleep(0.01)
        c._on_hub_frame("bulb1", {"Battery_remaining": 40})
        await _until(lambda: c.status.on is False)
        # Its own word on that does.
        await c.async_turn_on()
        await asyncio.sleep(0.01)
        c._on_hub_frame("bulb1", {"OnOff": 1})
        await c._check_task
        await close_all_hub_sessions()

    asyncio.run(run())
    assert asked == ["OnOff"]


def test_a_light_showing_a_colour_starts_with_a_usable_white():
    record = {**CHILD, "properties": {"OnOff": "1", "CCT": "0"}}
    c = BleMeshGatewayClient(record, HUB, "user1")
    assert c.status.cct == c.info.cct_min > 0


def test_a_light_that_has_reported_is_not_offline_because_the_cloud_repeats_it():
    asleep = {**CHILD, "online": False}
    c = BleMeshGatewayClient(asleep, HUB, "user1")
    c._on_hub_frame("bulb1", {"OnOff": 1})
    c.update_status_from_device(asleep)
    assert c.status.online is True
    c.update_status_from_device({**CHILD, "online": None})
    assert c.status.online is True
    c.update_status_from_device(asleep)  # silent for a whole refresh
    assert c.status.online is False


def test_a_blank_value_leaves_the_last_one():
    record = {**CHILD, "properties": {"OnOff": "1", "Dimming": "", "RGBW": None}}
    c = BleMeshGatewayClient(record, HUB, "user1")
    assert c.status.battery is None
    c._on_hub_frame("bulb1", {"Battery_remaining": 18, "Dimming": 40})
    c._on_hub_frame("bulb1", {"Battery_remaining": "", "Dimming": None, "OnOff": ""})
    assert (c.status.battery, c.status.on) == (18, True)
    assert c.status.dimming == round(40 * 255 / 100)


def test_a_colour_that_is_no_number_is_read_as_none_set():
    record = {**CHILD, "properties": {"OnOff": "1", "RGBW": "n/a"}}
    assert BleMeshGatewayClient(record, HUB, "user1").status.rgbw == (0, 0, 0, 0)


def test_brightness_never_rounds_down_to_off():
    from aidot_cameras.ble_gateway import _255_to_pct

    # 1/255 is ~0.4%, which would round to 0 == off.
    assert _255_to_pct(1) == 1
    assert _255_to_pct(255) == 100


def test_update_status_from_cloud_record():
    c = BleMeshGatewayClient(CHILD, HUB, "user1")
    c.update_status_from_device(
        {"online": False, "properties": {"OnOff": "0", "Dimming": "100"}}
    )
    assert c.status.online is False
    assert c.status.on is False
    assert c.status.dimming == 255


# --------------------------------------------------------------------------- #
# Session registry
# --------------------------------------------------------------------------- #


def test_hub_session_is_shared_and_moves_with_the_hub():
    async def run():
        await close_all_hub_sessions()
        a = get_hub_session("hub1", "192.0.2.20", KEY, "user1", "pw")
        heard = []
        a.add_listener(lambda dev_id, attr: heard.append(dev_id))
        assert get_hub_session("hub1", "192.0.2.20", KEY, "user1", "pw") is a
        # A DHCP move: the new address, and whoever listened goes on listening.
        assert get_hub_session("hub1", "192.0.2.99", KEY, "user1", "pw") is a
        assert a.hub_ip == "192.0.2.99"
        a._notify({"payload": {"devId": "bulb1", "attr": {"OnOff": 1}}})
        assert heard == ["bulb1"]
        await close_all_hub_sessions()
        assert get_hub_session("hub1", "192.0.2.20", KEY, "user1", "pw") is not a

    asyncio.run(run())


def test_the_hub_is_let_go_with_its_last_light(monkeypatch):
    async def run():
        hub = _FakeHub([_login_ok()])
        _dialled_is(monkeypatch, hub)
        await close_all_hub_sessions()
        one = BleMeshGatewayClient(CHILD, HUB, "user1")
        other = BleMeshGatewayClient({**CHILD, "id": "bulb2"}, HUB, "another-account")
        await one.async_keep_open()
        await one.async_close()
        await one.async_close()  # nothing left to stop
        assert list(ble_gateway._HUB_SESSIONS) == ["hub1"] and not hub.is_closing()
        await other.async_close()
        assert ble_gateway._HUB_SESSIONS == {} and hub.is_closing()

    asyncio.run(run())


def test_a_closed_light_does_not_take_the_hub_back(monkeypatch):
    """A service call that was under way when the entry was unloaded."""

    async def run():
        hub = _FakeHub([_login_ok()])
        _dialled_is(monkeypatch, hub)
        await close_all_hub_sessions()
        client = BleMeshGatewayClient(CHILD, HUB, "user1")
        await client.async_keep_open()
        session = client._hub_session()
        await client.async_close()
        with pytest.raises(BleMeshError, match="closed"):
            await client.async_turn_on()
        with pytest.raises(BleMeshError, match="closed"):
            await session.async_send_attributes("bulb1", {"OnOff": 1})
        client.update_hub({**HUB, "id": "hub2"})
        await client.async_keep_open()
        assert ble_gateway._HUB_SESSIONS == {} and not session.connected

    asyncio.run(run())


def test_a_light_moved_to_another_hub_takes_the_held_connection_along(monkeypatch):
    async def run():
        dialled = []

        async def fake_open_connection(host, port):
            dialled.append((host, _FakeHub([_login_ok()])))
            return dialled[-1][1], dialled[-1][1]

        monkeypatch.setattr(
            "aidot_cameras.ble_gateway.asyncio.open_connection", fake_open_connection
        )
        await close_all_hub_sessions()
        client = BleMeshGatewayClient(CHILD, HUB, "user1")
        await client.async_keep_open()
        client.update_hub(
            {**HUB, "id": "hub2", "properties": {"ipAddress": "192.0.2.21"}}
        )
        await _until(lambda: len(dialled) == 2)
        assert [host for host, _ in dialled] == ["192.0.2.20", "192.0.2.21"]
        assert dialled[0][1].is_closing()
        assert list(ble_gateway._HUB_SESSIONS) == ["hub2"]
        await client.async_close()

    asyncio.run(run())


def test_a_read_no_longer_needed_when_its_turn_comes_is_not_sent(monkeypatch):
    async def run():
        hub = _FakeHub([_login_ok()])
        _dialled_is(monkeypatch, hub)
        session = BleMeshHubSession("hub1", "192.0.2.20", KEY, "user1", "hubpw")
        await session.async_keep_open()
        assert await session.async_read("bulb1", "OnOff", unless=lambda: True) is None
        await session.async_close()
        return [m["method"] for m in hub.sent]

    assert asyncio.run(run()) == ["loginReq"]


def test_a_cloud_record_with_no_news_tells_nobody():
    c = BleMeshGatewayClient(CHILD, HUB, "user1")
    told = []
    c.on_status_update = told.append
    c.update_status_from_device(CHILD)
    assert told == []
    c.update_status_from_device({**CHILD, "online": False})
    assert len(told) == 1


def test_a_hub_that_moves_while_connected_is_dialled_at_its_new_address(monkeypatch):
    async def run():
        dialled, hubs = [], []

        async def fake_open_connection(host, port):
            dialled.append(host)
            hubs.append(_FakeHub([_login_ok(), _set_ok()]))
            return hubs[-1], hubs[-1]

        monkeypatch.setattr(
            "aidot_cameras.ble_gateway.asyncio.open_connection", fake_open_connection
        )
        await close_all_hub_sessions()
        client = BleMeshGatewayClient(CHILD, HUB, "user1")
        await client.async_keep_open()
        client.update_hub({**HUB, "properties": {}})  # offline: no address listed
        assert client._hub_ip == "192.0.2.20"
        client.update_hub({**HUB, "properties": {"ipAddress": "192.0.2.99"}})
        assert await client.async_turn_on() is True
        await close_all_hub_sessions()
        return dialled

    assert asyncio.run(run()) == ["192.0.2.20", "192.0.2.99"]


def test_a_login_given_up_on_leaves_no_connection_behind(monkeypatch):
    """Cancelled between connecting and the login's answer, the connection must
    not pass for an open one: nothing would read it."""

    async def run():
        hub = _FakeHub([])  # takes the login and never answers
        opened = asyncio.Event()

        async def fake_open_connection(host, port):
            opened.set()
            return hub, hub

        monkeypatch.setattr(
            "aidot_cameras.ble_gateway.asyncio.open_connection", fake_open_connection
        )
        session = BleMeshHubSession("hub1", "192.0.2.20", KEY, "user1", "hubpw")
        command = asyncio.create_task(
            session.async_send_attributes("bulb1", {"OnOff": 1}, "bulbpw")
        )
        await opened.wait()
        await asyncio.sleep(0.01)
        command.cancel()
        with pytest.raises(asyncio.CancelledError):
            await command
        return session.connected, hub.is_closing()

    assert asyncio.run(run()) == (False, True)


def test_our_own_login_sent_back_is_not_a_login(monkeypatch):
    """A host that merely echoes what it gets does not hold the hub's key."""

    async def run():
        hub = _FakeHub([{"method": "loginReq", "payload": {"ascNumber": 1}}])

        _dialled_is(monkeypatch, hub)
        session = BleMeshHubSession("hub1", "192.0.2.20", KEY, "user1", "hubpw")
        with pytest.raises(BleMeshError, match="login rejected"):
            await session.async_send_attributes("bulb1", {"OnOff": 1})
        return session.connected

    assert asyncio.run(run()) is False


def test_many_lights_asking_dial_an_unreachable_hub_once(monkeypatch):
    async def run():
        dialled = []

        async def fake_open_connection(host, port):
            dialled.append(host)
            raise OSError("no route to host")

        monkeypatch.setattr(
            "aidot_cameras.ble_gateway.asyncio.open_connection", fake_open_connection
        )
        session = BleMeshHubSession("hub1", "192.0.2.20", KEY, "user1", "hubpw")
        await asyncio.gather(*(session.async_keep_open() for _ in range(19)))
        await session.async_close()
        return dialled

    assert asyncio.run(run()) == ["192.0.2.20"]


# --------------------------------------------------------------------------- #
# Replies are matched on seq; other frames are state, or nothing
# --------------------------------------------------------------------------- #


def test_a_late_answer_to_another_request_is_not_taken_for_ours(monkeypatch):
    """A sleeping light answers seconds late, so the answer to an earlier
    request can be the first frame after ours (seen on a real hub)."""

    async def run():
        stale = {"method": "getDevAttrResp", "seq": "g000", "ack": {"code": -10}}
        session, _hub = await _session_with(
            monkeypatch, [_login_ok(), [stale, _set_ok()]]
        )
        return await session.async_send_attributes("bulb1", {"OnOff": 1}, "bulbpw")

    assert asyncio.run(run()) is True


def test_a_refused_command_is_not_reported_as_sent(monkeypatch):
    async def run():
        refused = {"method": "setDevAttrResp", "ack": {"code": -10, "desc": "fail"}}
        session, _hub = await _session_with(monkeypatch, [_login_ok(), refused])
        return await session.async_send_attributes("bulb1", {"OnOff": 1}, "bulbpw")

    assert asyncio.run(run()) is False


def test_a_state_frame_from_the_hub_reaches_the_light_it_names(monkeypatch):
    async def run():
        pushed = {
            "_unsolicited": True,
            "payload": {"devId": "bulb1", "attr": {"OnOff": 0, "Dimming": 20}},
        }
        other = {
            "_unsolicited": True,
            "payload": {"devId": "bulb2", "attr": {"OnOff": 1}},
        }
        hub = _FakeHub([_login_ok(), [pushed, other, _set_ok()]])

        _dialled_is(monkeypatch, hub)
        await close_all_hub_sessions()
        client = BleMeshGatewayClient(CHILD, HUB, "user1")
        assert client.status.on is True
        # The command sets the colour temperature; the frame the hub sent by
        # itself is what says the light is off and at 20 %.
        assert await client.async_set_attributes({"CCT": 4000}) is True
        await close_all_hub_sessions()
        return client.status

    status = asyncio.run(run())
    assert status.on is False
    assert status.dimming == round(20 * 255 / 100)
    assert status.cct == 4000


def test_an_answer_to_a_read_is_never_taken_for_state(monkeypatch):
    """A read of several attributes comes back from the hub with every value
    under the first name (``{"OnOff": 62}`` for a brightness of 62)."""

    async def run():
        mislabelled = {
            "method": "getDevAttrResp",
            "seq": "g111",
            "ack": {"code": 200},
            "payload": {"devId": "bulb1", "attr": {"OnOff": 62}},
        }
        seen = []
        session, _hub = await _session_with(
            monkeypatch, [_login_ok(), [mislabelled, _set_ok()]]
        )
        session.add_listener(lambda dev_id, attr: seen.append((dev_id, attr)))
        await session.async_send_attributes("bulb1", {"CCT": 4000}, "bulbpw")
        return seen

    assert asyncio.run(run()) == []


# --------------------------------------------------------------------------- #
# The connection is held open: that is how a light's state arrives
# --------------------------------------------------------------------------- #


async def _until(predicate, timeout=2.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        assert asyncio.get_running_loop().time() < deadline, "condition never held"
        await asyncio.sleep(0.005)


def test_a_light_that_changes_by_itself_is_heard_with_no_command_sent(monkeypatch):
    """A solar light switched itself off 45 s after being switched on in
    daylight; the hub said so in a frame nobody had asked for."""

    async def run():
        hub = _FakeHub([_login_ok()])

        _dialled_is(monkeypatch, hub)
        await close_all_hub_sessions()
        client = BleMeshGatewayClient(CHILD, HUB, "user1")
        seen = []
        client.on_status_update = seen.append
        await client.async_keep_open()
        assert client.status.on is True
        hub.push(
            {"ack": {"code": 200}, "payload": {"devId": "bulb1", "attr": {"OnOff": 0}}}
        )
        await _until(lambda: seen)
        await close_all_hub_sessions()
        return client.status.on, [m["method"] for m in hub.sent]

    is_on, sent = asyncio.run(run())
    assert is_on is False
    assert "setDevAttrReq" not in sent


def _value(name, value):
    return {
        "method": "getDevAttrResp",
        "ack": {"code": 200},
        "payload": {"devId": "bulb1", "attr": {name: value}},
    }


def test_a_light_is_asked_what_was_missed_when_the_connection_is_made(monkeypatch):
    """Switched off from the phone app while the app had the hub: the cloud said
    off before and says off now, so only the light can tell."""

    async def run():
        hub = _FakeHub([_login_ok(), _value("OnOff", 1), _value("Dimming", 20)])

        _dialled_is(monkeypatch, hub)
        await close_all_hub_sessions()
        off = {**CHILD, "properties": {"OnOff": "0", "Dimming": "90"}}
        client = BleMeshGatewayClient(off, HUB, "user1")
        await client.async_keep_open()
        await _until(lambda: client.status.dimming == round(20 * 255 / 100))
        await close_all_hub_sessions()
        return client.status.on, [m["payload"].get("attr") for m in hub.sent[1:]]

    # One attribute a request: the hub muddles the answers to several.
    assert asyncio.run(run()) == (True, [["OnOff"], ["Dimming"]])


def test_a_command_the_light_never_confirms_is_checked(monkeypatch):
    monkeypatch.setattr("aidot_cameras.ble_gateway._CONFIRM_S", 0.01)

    async def run():
        hub = _FakeHub([_login_ok(), _value("OnOff", 0), _set_ok()])

        _dialled_is(monkeypatch, hub)
        await close_all_hub_sessions()
        client = BleMeshGatewayClient(CHILD, HUB, "user1")
        await client.async_keep_open()
        await _until(lambda: client.status.on is False)
        hub._responses += [_value("OnOff", 0)]
        await client.async_turn_on()
        assert client.status.on is True  # acked by the hub
        await _until(lambda: client.status.on is False)  # denied by the light
        await close_all_hub_sessions()

    asyncio.run(run())


def test_a_hub_without_power_is_found_out_by_one_command(monkeypatch):
    monkeypatch.setattr("aidot_cameras.ble_gateway._READ_TIMEOUT", 0.05)

    async def run():
        session, hub = await _session_with(monkeypatch, [_login_ok()])
        await session.async_keep_open()
        hub.mute = True
        await asyncio.sleep(0.01)
        assert await session.async_send_attributes("bulb1", {"OnOff": 1}) is False
        sent = len(hub.sent)
        with pytest.raises(BleMeshError, match="did not answer just now"):
            await session.async_send_attributes("bulb2", {"OnOff": 1})
        assert len(hub.sent) == sent
        await session.async_close()

    asyncio.run(run())


def test_a_setup_that_is_cancelled_keeps_nothing_open(monkeypatch):
    async def run():
        session, _hub = await _session_with(monkeypatch, [])
        opening = asyncio.create_task(session.async_keep_open())
        await asyncio.sleep(0.01)
        opening.cancel()
        with pytest.raises(asyncio.CancelledError):
            await opening
        return session._keep_open, session.connected

    assert asyncio.run(run()) == (False, False)


def test_a_new_address_is_dialled_at_once_not_after_the_old_ones_wait(monkeypatch):
    async def run():
        dialled = []

        async def fake_open_connection(host, port):
            dialled.append(host)
            if host == "192.0.2.20":
                raise OSError("no route to host")
            hub = _FakeHub([_login_ok()])
            return hub, hub

        monkeypatch.setattr(
            "aidot_cameras.ble_gateway.asyncio.open_connection", fake_open_connection
        )
        session = BleMeshHubSession("hub1", "192.0.2.20", KEY, "user1", "hubpw")
        await session.async_keep_open()  # fails; the next try is 30 s away
        await asyncio.sleep(0)
        session.move_to("192.0.2.99", KEY, "hubpw")
        await _until(lambda: session.connected)
        await session.async_close()
        return dialled

    assert asyncio.run(run()) == ["192.0.2.20", "192.0.2.99"]


def test_a_light_moved_to_another_hub_leaves_the_first_ones_session_alone():
    async def run():
        await close_all_hub_sessions()
        moved = BleMeshGatewayClient(CHILD, HUB, "user1")
        BleMeshGatewayClient({**CHILD, "id": "bulb2"}, HUB, "user1")
        first = ble_gateway._HUB_SESSIONS["hub1"]
        hub2 = {**HUB, "id": "hub2", "properties": {"ipAddress": "192.0.2.21"}}
        moved.update_hub({**hub2, "properties": {}})  # not usable yet
        assert moved.hub_id == "hub1"
        moved.update_hub(hub2)
        assert moved.hub_id == "hub2"
        assert first.hub_ip == "192.0.2.20" and len(first._listeners) == 1
        assert len(ble_gateway._HUB_SESSIONS["hub2"]._listeners) == 1
        await close_all_hub_sessions()

    asyncio.run(run())


def test_the_held_connection_has_a_heartbeat(monkeypatch):
    monkeypatch.setattr("aidot_cameras.ble_gateway._PING_S", 0.01)

    async def run():
        session, hub = await _session_with(monkeypatch, [_login_ok()])
        await session.async_keep_open()
        await _until(lambda: hub.pings >= 2)
        still = session.connected
        await session.async_close()
        return still

    assert asyncio.run(run()) is True


def test_a_connection_the_hub_ended_is_taken_back_only_after_a_wait(monkeypatch):
    """The hub allows one session, so the phone app logging in ends ours."""
    monkeypatch.setattr("aidot_cameras.ble_gateway._RECONNECT_FIRST_S", 0.05)
    opened = []

    async def run():
        async def fake_open_connection(host, port):
            hub = _FakeHub([_login_ok(), _set_ok()])
            opened.append(hub)
            return hub, hub

        monkeypatch.setattr(
            "aidot_cameras.ble_gateway.asyncio.open_connection", fake_open_connection
        )
        session = BleMeshHubSession("hub1", "192.0.2.20", KEY, "user1", "hubpw")
        await session.async_keep_open()
        opened[0].close()
        await _until(lambda: not session.connected)
        at_once = len(opened)
        await _until(lambda: len(opened) == 2 and session.connected)
        await session.async_close()
        return at_once

    assert asyncio.run(run()) == 1


def test_a_command_connects_at_once_after_the_hub_ended_the_connection(monkeypatch):
    monkeypatch.setattr("aidot_cameras.ble_gateway._RECONNECT_FIRST_S", 3600)
    opened = []

    async def run():
        async def fake_open_connection(host, port):
            hub = _FakeHub([_login_ok(), _set_ok()])
            opened.append(hub)
            return hub, hub

        monkeypatch.setattr(
            "aidot_cameras.ble_gateway.asyncio.open_connection", fake_open_connection
        )
        session = BleMeshHubSession("hub1", "192.0.2.20", KEY, "user1", "hubpw")
        await session.async_keep_open()
        opened[0].close()
        await _until(lambda: not session.connected)
        ok = await session.async_send_attributes("bulb1", {"OnOff": 1}, "bulbpw")
        await session.async_close()
        return ok

    assert asyncio.run(run()) is True
    assert len(opened) == 2


def test_a_closed_session_stays_closed(monkeypatch):
    monkeypatch.setattr("aidot_cameras.ble_gateway._RECONNECT_FIRST_S", 0.01)
    opened = []

    async def run():
        async def fake_open_connection(host, port):
            hub = _FakeHub([_login_ok()])
            opened.append(hub)
            return hub, hub

        monkeypatch.setattr(
            "aidot_cameras.ble_gateway.asyncio.open_connection", fake_open_connection
        )
        session = BleMeshHubSession("hub1", "192.0.2.20", KEY, "user1", "hubpw")
        await session.async_keep_open()
        await session.async_close()
        await asyncio.sleep(0.1)
        return session.connected

    assert asyncio.run(run()) is False
    assert len(opened) == 1


# --------------------------------------------------------------------------- #
# Opt-in, and easy to drop
# --------------------------------------------------------------------------- #


def test_mesh_lights_are_paired_with_their_hub_from_the_skipped_records():
    keyless = dict(CHILD)
    sensor = {**keyless, "id": "s1", "type": "Sensor_Motion"}
    stray = {**keyless, "id": "b9", "directGateway": "another-hub"}
    wifi = {"id": "w1", "type": "light", "aesKey": ["k" * 16]}
    pairs = mesh_light_records([HUB, wifi], [keyless, sensor, stray])
    assert [(light["id"], hub["id"]) for light, hub in pairs] == [("bulb1", "hub1")]


def test_capabilities_come_from_reported_attributes_without_product_data():
    """The A000141 flood light reports CCT and Dimming and no RGBW."""
    record = dict(CHILD)
    record["properties"] = {"OnOff": "0", "Dimming": "50", "CCT": "4000"}
    info = BleMeshGatewayClient(record, HUB, "user1").info
    assert (info.enable_rgbw, info.enable_cct) == (False, True)


def test_the_account_list_does_not_return_mesh_lights_by_default():
    """An integration that is handed a light logs in to it on the LAN, so the
    mesh lights are kept apart: asked for, never returned unasked."""
    import inspect

    from aidot_cameras import client

    source = inspect.getsource(client.CameraClient.async_get_all_device)
    assert '"skipped_devices": skipped' in source
    assert "final_device_list.append(device)" in source
    assert source.count("skipped.append(device)") == 1


def test_nothing_else_in_the_package_depends_on_this_module():
    """Carried code, built to be deleted: removing it must take one module,
    its tests and the marked lines in the account client."""
    import ast

    from tests.ast_guards import package_modules

    offenders = []
    for path in package_modules():
        if path.name == "ble_gateway.py":
            continue
        for node in ast.walk(ast.parse(path.read_text())):
            names = []
            if isinstance(node, ast.Name):
                names = [node.id]
            elif isinstance(node, ast.Attribute):
                names = [node.attr]
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                names = [a.name for a in node.names] + [
                    getattr(node, "module", "") or ""
                ]
            if any("ble_gateway" in n or "BleMesh" in n for n in names):
                offenders.append(f"{path.name}:{node.lineno}")
    assert not offenders, "references outside the module: %s" % offenders


def test_battery_charging_and_signal_follow_the_cloud_and_the_hub(monkeypatch):
    record = {
        **CHILD,
        "properties": {
            **CHILD["properties"],
            "Battery_remaining": "18",
            "chargeState": "0",
            "meshNetRssi": "-40",
        },
    }

    async def run():
        hub = _FakeHub([_login_ok()])

        _dialled_is(monkeypatch, hub)
        await close_all_hub_sessions()
        client = BleMeshGatewayClient(record, HUB, "user1")
        seeded = (
            client.status.battery,
            client.status.charging,
            client.status.mesh_rssi,
        )
        seen = []
        client.on_status_update = seen.append
        await client.async_keep_open()
        # As the hub sent it for a real light: the cloud's 18 % was stale.
        hub.push(
            {
                "payload": {
                    "devId": "bulb1",
                    "idx": 1,
                    "attr": {"Battery_remaining": 13, "chargeState": 1},
                }
            }
        )
        await _until(lambda: seen)
        await close_all_hub_sessions()
        return seeded, (client.status.battery, client.status.charging)

    seeded, pushed = asyncio.run(run())
    assert seeded == (18, False, -40)
    assert pushed == (13, True)


def test_a_light_without_a_battery_reports_none():
    status = BleMeshGatewayClient(CHILD, HUB, "user1").status
    assert (status.battery, status.charging, status.mesh_rssi) == (None, None, None)


def test_a_failed_relay_is_a_connection_error():
    assert issubclass(BleMeshError, ConnectionError)
