"""Privacy and detection zones: what is sent, and what an answer means."""

from __future__ import annotations

import asyncio
import json

import pytest

from aidot_cameras.camera.zones import MAX_ZONES, Zone
from aidot_cameras.camera.zones import positions_from_zones, zones_from_positions

DOOR = Zone(0.1, 0.2, 0.4, 0.6)
DOOR_SENT = {
    "id": 1,
    "point1": ["0.10", "0.20"],
    "point2": ["0.40", "0.20"],
    "point3": ["0.40", "0.60"],
    "point4": ["0.10", "0.60"],
}


@pytest.fixture
def camera(make_camera_device_client):
    def _make(answer, model="A001064"):
        cam = make_camera_device_client(model)
        cam.sent = []

        async def _query(action, params=None, **kw):
            cam.sent.append((action, None))
            return answer

        async def _action(action, params, **kw):
            cam.sent.append((action, params["roi"][0]))
            return True

        async def _awake(**kw):
            """Not what is tested here."""

        cam.async_query_device_action = _query
        cam.async_trigger_device_action = _action
        cam.async_confirm_device_action = _action
        cam._wake_to_answer = _awake
        return cam

    return _make


def test_a_zone_is_sent_as_the_app_sends_it_and_reads_back_the_same():
    assert positions_from_zones([DOOR]) == [DOOR_SENT]
    assert zones_from_positions([DOOR_SENT]) == [DOOR]


@pytest.mark.parametrize(
    "corners",
    [(0.5, 0, 0.5, 1), (0.6, 0, 0.5, 1), (-0.1, 0, 1, 1), (0, 0, 1.1, 1)]
    + [(0, 0, float("nan"), 1), ("0", 0, 1, 1), (0.501, 0, 0.504, 1)],
)
def test_a_zone_that_is_no_part_of_the_picture_is_refused(corners):
    with pytest.raises(ValueError):
        Zone(*corners)


@pytest.mark.parametrize(
    "position",
    [None, "x", {}, {"point1": ["0", "0"]}, {"point1": ["a", "0"], "point3": [1, 1]}]
    + [{f"point{n}": ["0.00", "0.00"] for n in range(1, 5)}],
)
def test_an_unused_or_broken_place_is_no_zone(position):
    assert zones_from_positions([position, DOOR_SENT]) == [DOOR]


@pytest.mark.parametrize("answer", [None, [], {}, {"roi": None}, {"roi": []}])
def test_no_answer_is_unknown_and_not_no_zones(camera, answer):
    cam = camera(answer)
    assert asyncio.run(cam.async_get_privacy_zones()) is None
    assert asyncio.run(cam.async_get_detection_zones()) is None


GET, SET = "getRoiPrivacy", "setRoiPrivacy"


def test_reading_the_privacy_zones_puts_the_cover_back_at_once(camera):
    """The question itself takes the cover off, on every model."""
    cam = camera({"roi": [{"position": [DOOR_SENT]}]})
    assert asyncio.run(cam.async_get_privacy_zones()) == [DOOR]
    assert cam.sent == [(GET, None), (SET, {"position": [DOOR_SENT]})]


def test_a_picture_without_zones_has_no_cover_to_put_back(camera):
    cam = camera({"roi": [{}]})  # what all three models answer then
    assert asyncio.run(cam.async_get_privacy_zones()) == []
    assert cam.sent == [(GET, None)]


def test_a_question_that_was_heard_and_not_answered_leaves_the_cover_on(camera):
    cam = camera(None)
    asyncio.run(cam.async_set_privacy_zones([DOOR]))
    cam.sent.clear()
    assert asyncio.run(cam.async_get_privacy_zones()) is None
    # Asked once more, for the zones it has now rather than those of before.
    assert cam.sent == [(GET, None), (GET, None), (SET, {"position": [DOOR_SENT]})]


def test_a_cover_that_may_be_off_is_said_in_the_log(camera, caplog):
    cam = camera({"roi": [{"position": [DOOR_SENT]}]})

    async def _refused(action, params, **kw):
        return False

    cam.async_confirm_device_action = _refused
    asyncio.run(cam.async_get_privacy_zones())
    assert "may not cover the picture" in caplog.text


@pytest.mark.parametrize("answer", [None, {"roi": [{}]}])
def test_setting_privacy_zones_takes_the_old_cover_off_first(camera, answer):
    """The A001064 does not draw a new cover over an old one."""
    cam = camera(answer)
    asyncio.run(cam.async_set_privacy_zones([DOOR]))
    asyncio.run(cam.async_set_privacy_zones([]))
    assert cam.sent == [
        (GET, None),
        (SET, {"position": [DOOR_SENT]}),
        (GET, None),
        (SET, {"position": []}),
    ]


def test_more_zones_than_a_camera_keeps_are_refused_before_anything_is_sent(camera):
    """They overrun a buffer in the camera, which keeps them over a restart."""
    cam = camera({"roi": [{"humanDetect": 1}]})
    many = [DOOR] * (MAX_ZONES + 1)
    with pytest.raises(ValueError):
        asyncio.run(cam.async_set_privacy_zones(many))
    with pytest.raises(ValueError):
        asyncio.run(cam.async_set_detection_zones(many))
    assert cam.sent == []


@pytest.mark.parametrize("switch", [0, 1])
def test_detection_zones_leave_the_detection_types_as_they_are(camera, switch):
    kept = {"humanDetect": 1, "petDetect": 0}
    cam = camera({"roi": [{**kept, "publicZone": switch}]})
    asyncio.run(cam.async_set_detection_zones([DOOR]))
    asyncio.run(cam.async_set_detection_zones([]))
    assert [params for _, params in cam.sent if params] == [
        {**kept, "publicZone": 1, "position": [DOOR_SENT]},
        {**kept, "publicZone": switch, "position": []},
    ]


@pytest.mark.parametrize(
    "model, switch, used",
    [("A001064", 0, True), ("A001513", 0, True), ("A000088", 0, False)]
    + [("A000088", 1, True)],
)
def test_only_the_zones_a_camera_uses_are_its_detection_zones(
    camera, model, switch, used
):
    cam = camera({"roi": [{"publicZone": switch, "position": [DOOR_SENT]}]}, model)
    zones = asyncio.run(cam.async_get_detection_zones())
    assert zones == ([DOOR] if used else [])


def test_a_camera_that_does_not_answer_keeps_its_detection_settings(camera):
    cam = camera(None)
    assert asyncio.run(cam.async_set_detection_zones([DOOR])) is False
    assert [params for _, params in cam.sent if params] == []


def test_a_detection_type_is_changed_with_the_zones_in_a_safe_form(camera):
    """A corner that is a number, sent back as one, is read as an address."""
    numbers = {f"point{n}": [float(v) for v in DOOR_SENT[f"point{n}"]] for n in "1234"}
    cam = camera({"roi": [{"humanDetect": 0, "position": [numbers]}]})
    asyncio.run(cam.async_set_detection_type("humanDetect", True))
    assert cam.sent[-1] == (
        "setRoiHuman",
        {"humanDetect": 1, "position": [DOOR_SENT]},
    )


def test_the_answer_ends_the_wait_and_only_this_cameras_does(
    make_camera_device_client,
):
    """While the camera waits for its zones the picture is uncovered."""
    cam = make_camera_device_client("A001064")

    def _message(device, action=GET, out=None):
        body = {"devId": device, "action": action, "out": out}
        return "iot/v1/c/u/device/devActionResp", json.dumps({"payload": body})

    zones = {"roi": [{"position": [DOOR_SENT]}]}
    heard = [
        ("iot/v1/c/u/x", "{"),
        _message("other", out=zones),
        _message(cam.device_id, "getRoiHuman", zones),
        _message(cam.device_id),
        _message(cam.device_id, out=zones),
        _message(cam.device_id, out={"roi": []}),
    ]
    taken = []

    async def _request(items, topics, timeout, *, until=None):
        for message in heard:
            taken.append(message)
            if until(*message):
                break
        return taken, {}

    cam._persistent_request = _request
    out = asyncio.run(cam.async_query_device_action(GET, first_answer=True))
    assert out == zones
    assert len(taken) == 5


WINDOW = Zone(0.5, 0.5, 0.9, 0.9)


@pytest.fixture
def broker(make_camera_device_client):
    """A camera behind its broker: a question takes its cover off, and only
    zones that arrive put one back."""

    def _make(model="A001064", zones=(DOOR,)):
        cam = make_camera_device_client(model)
        cam.published, cam.covered = [], True
        cam.stored = positions_from_zones(zones)
        cam.lose, cam.mute, cam.code = [], [], 200
        cam.seconds = 0.02

        async def _request(items, topics, timeout, *, until=None):
            message = json.loads(items[-1][1])
            body = message["payload"]
            action = body.get("action") or next(iter(body.get("attr") or {}), None)
            cam.published.append(action)
            if action in cam.lose:
                cam.lose.remove(action)
                await asyncio.sleep(cam.seconds)
                return [], {}
            out = None
            if action == GET:
                cam.covered, out = False, {"roi": [{"position": cam.stored}]}
            elif action == SET and cam.code == 200:
                cam.covered, cam.stored = True, body["in"]["roi"][0]["position"]
            await asyncio.sleep(cam.seconds)
            if action in cam.mute:
                cam.mute.remove(action)
                return [], {}
            answer = {
                "seq": message["seq"],
                "ack": {"code": cam.code if action == SET else 200},
                "payload": {"devId": cam.device_id, "action": action, "out": out},
            }
            found = ("iot/v1/c/u/device/devActionResp", json.dumps(answer))
            if until is not None:
                until(*found)
            return [found], {}

        async def _awake(**kw):
            """Not what is tested here."""

        cam._persistent_request = _request
        cam._wake_to_answer = _awake
        return cam

    return _make


@pytest.mark.parametrize("change", [False, True])
def test_a_caller_that_is_cancelled_does_not_leave_the_cover_off(broker, change):
    cam = broker()

    async def _run():
        call = cam.async_set_privacy_zones([WINDOW]) if change else None
        task = asyncio.create_task(call or cam.async_get_privacy_zones())
        await asyncio.sleep(0.01)
        assert not cam.covered
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0.1)

    asyncio.run(_run())
    assert cam.covered
    assert zones_from_positions(cam.stored) == [WINDOW if change else DOOR]


def test_a_caller_cancelled_before_its_turn_sends_nothing(broker):
    cam = broker()

    async def _run():
        first = asyncio.create_task(cam.async_get_privacy_zones())
        await asyncio.sleep(0.01)
        second = asyncio.create_task(cam.async_set_privacy_zones([WINDOW]))
        await asyncio.sleep(0)
        second.cancel()
        assert await first == [DOOR]
        await asyncio.sleep(0.05)
        assert await cam.async_get_privacy_zones() == [DOOR]  # the lock is free

    asyncio.run(_run())
    assert cam.published == [GET, SET, GET, SET]


def test_reading_while_zones_are_set_does_not_bring_the_old_ones_back(broker):
    cam = broker()

    async def _run():
        change = asyncio.create_task(cam.async_set_privacy_zones([WINDOW]))
        await asyncio.sleep(0.01)
        assert await cam.async_get_privacy_zones() == [WINDOW]
        assert await change is True

    asyncio.run(_run())
    assert zones_from_positions(cam.stored) == [WINDOW]


def test_zones_that_got_lost_are_sent_again(broker, caplog):
    cam = broker()
    cam.lose = [SET]
    assert asyncio.run(cam.async_get_privacy_zones()) == [DOOR]
    assert cam.covered and "may not cover" not in caplog.text


def test_zones_no_camera_confirmed_are_not_reported_as_set(broker, caplog):
    cam = broker()
    cam.lose = [SET] * 4
    assert asyncio.run(cam.async_set_privacy_zones([WINDOW])) is False
    assert cam._privacy_zones_known is None
    assert "may not cover the picture" in caplog.text


def test_after_a_refused_set_the_old_cover_goes_back(broker):
    cam = broker()
    real = cam.async_confirm_device_action

    async def _refuse_the_new(action, params, **kw):
        if params["roi"][0]["position"] == positions_from_zones([WINDOW]):
            return False
        return await real(action, params, **kw)

    cam.async_confirm_device_action = _refuse_the_new
    assert asyncio.run(cam.async_set_privacy_zones([WINDOW])) is False
    assert cam.covered and zones_from_positions(cam.stored) == [DOOR]


def test_a_lost_answer_is_asked_for_again_before_old_zones_are_used(broker):
    """Zones added in the app since must not be overwritten."""
    cam = broker(zones=(DOOR, WINDOW))
    cam._privacy_zones_known = [DOOR]
    cam.mute = [GET]
    assert asyncio.run(cam.async_get_privacy_zones()) == [DOOR, WINDOW]
    assert zones_from_positions(cam.stored) == [DOOR, WINDOW]


def test_a_cover_nobody_can_put_back_is_said_in_the_log(broker, caplog):
    cam = broker()
    cam.mute = [GET, GET]
    assert asyncio.run(cam.async_get_privacy_zones()) is None
    assert "may not cover the picture" in caplog.text


def test_zones_that_cannot_be_read_are_said_in_the_log(broker, caplog):
    cam = broker()
    unused = {f"point{n}": ["0.00", "0.00"] for n in range(1, 5)}
    cam.stored = [DOOR_SENT, unused]
    asyncio.run(cam.async_get_privacy_zones())
    assert "could not be read" not in caplog.text
    cam.stored = [DOOR_SENT, {"point1": ["a", "0"]}]
    asyncio.run(cam.async_get_privacy_zones())
    assert "1 of its zones could not be read" in caplog.text


@pytest.mark.parametrize(
    "seq, ack, said",
    [("mine", {"code": 200}, True), ("mine", {"code": 0}, True)]
    + [("mine", {"code": 500}, False), (None, None, True)]
    + [(None, {"code": 500}, False)],
)
def test_only_the_cameras_own_answer_confirms(
    make_camera_device_client, seq, ack, said
):
    cam = make_camera_device_client("A001064")
    strangers = [
        "[]",
        json.dumps({"payload": ["x"]}),
        json.dumps({"seq": "1", "ack": {"code": 200}}),
        json.dumps({"payload": {"devId": "other", "action": SET}}),
        json.dumps({"payload": {"devId": cam.device_id, "action": GET}}),
    ]

    async def _request(items, topics, timeout, *, until=None):
        sent = json.loads(items[-1][1])
        body = {"devId": cam.device_id, "action": SET}
        its = {"seq": sent["seq"] if seq else "x", "ack": ack, "payload": body}
        found = [("iot/v1/c/u/device/devActionResp", raw) for raw in strangers]
        assert not any(until(*f) for f in found)
        if cam.silent:
            return found, {}
        found.append((found[0][0], json.dumps(its)))
        assert until(*found[-1])
        return found, {}

    cam._persistent_request = _request
    cam.silent = False
    assert asyncio.run(cam.async_confirm_device_action(SET, {})) is said
    cam.silent = True
    assert asyncio.run(cam.async_confirm_device_action(SET, {})) is None
