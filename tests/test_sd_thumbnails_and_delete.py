"""Card recording thumbnails (0x4b9/0x4ba) and deletion (0x4b7/0x4b8).

Layouts as the official app builds and reads them: the thumbnail request is a
request channel then each recording's start as epoch seconds; each reply is that
channel, the start, and the picture. The delete request is a fixed 14-byte
head then each recording's STimeDay and index.
"""

from __future__ import annotations

import asyncio
import struct
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from aidot_cameras.camera.constants import (
    IOTYPE_USER_IPCAM_DELLISTEVENT_REQ,
    IOTYPE_USER_IPCAM_DELLISTEVENT_RESP,
    IOTYPE_USER_IPCAM_LISTEVENT_RESP,
    IOTYPE_USER_IPCAM_SD_THUMBNAIL_REQ,
    IOTYPE_USER_IPCAM_SD_THUMBNAIL_RESP,
)
from aidot_cameras.camera.sd_events import SdEvent, _stimeday, stimeday
from aidot_cameras.camera.sd_listing import (
    _JPEG_TAIL_WINDOW,
    _SD_DELETE_MAX,
    _record_epoch_s,
    _trim_jpeg_tail,
    parse_sd_thumbnail,
    sd_delete_request,
    sd_thumbnail_request,
)

REC = SdEvent(2026, 11, 9, 14, 5, 7, channel=0, event=2, status=0)
REC2 = SdEvent(2026, 11, 9, 20, 5, 0, channel=0, event=1, status=0)


def test_the_record_start_is_epoch_seconds_in_utc():
    assert _record_epoch_s(REC) == 1794233107  # 2026-11-09T14:05:07Z


def test_the_thumbnail_request_is_channel_then_starts():
    req = sd_thumbnail_request([REC, REC2], 7)
    assert len(req) == 4 + 8 * 2
    assert struct.unpack_from("<I", req, 0)[0] == 7
    assert struct.unpack_from("<q", req, 4)[0] == _record_epoch_s(REC)
    assert struct.unpack_from("<q", req, 12)[0] == _record_epoch_s(REC2)


def test_a_thumbnail_reply_is_channel_time_and_picture():
    payload = struct.pack("<Iq", 7, _record_epoch_s(REC)) + b"\xff\xd8JPEG"
    assert parse_sd_thumbnail(payload) == (7, _record_epoch_s(REC), b"\xff\xd8JPEG")
    assert parse_sd_thumbnail(b"\x00" * 11) is None


# A small but well-formed picture: start marker, some data, end marker.
JPEG = b"\xff\xd8" + b"\x11\x22\x33" * 20 + b"\xff\xd9"


def _reply(picture: bytes) -> bytes:
    return struct.pack("<Iq", 7, _record_epoch_s(REC)) + picture


def test_a_clean_jpeg_is_returned_unchanged():
    assert _trim_jpeg_tail(JPEG) == JPEG
    assert parse_sd_thumbnail(_reply(JPEG)) == (7, _record_epoch_s(REC), JPEG)


def test_bytes_after_the_end_marker_are_removed():
    # What the camera sends: the picture, then 4 more bytes.
    assert _trim_jpeg_tail(JPEG + b"\x00\x01\x02\x03") == JPEG
    assert parse_sd_thumbnail(_reply(JPEG + b"\x00\x01\x02\x03"))[2] == JPEG
    # Up to the whole window is removed.
    assert _trim_jpeg_tail(JPEG + b"\x00" * _JPEG_TAIL_WINDOW) == JPEG


def test_trailing_bytes_holding_ff_are_removed():
    assert _trim_jpeg_tail(JPEG + b"\xff\xff\x00\xff") == JPEG
    assert _trim_jpeg_tail(JPEG + b"\xff") == JPEG
    assert _trim_jpeg_tail(JPEG + b"\xd9\xff\x00\xd9") == JPEG


def test_trailing_bytes_that_read_as_an_end_marker_are_removed_too():
    # The cut is at the picture's own marker, the first one in the tail, not
    # at one the appended bytes happen to spell.
    assert _trim_jpeg_tail(JPEG + b"\xff\xd9\x00\x01") == JPEG
    assert _trim_jpeg_tail(JPEG + b"\x00\x01\xff\xd9") == JPEG
    assert _trim_jpeg_tail(JPEG + b"\xff\xd9\xff\xd9") == JPEG
    assert (
        _trim_jpeg_tail(JPEG + b"\x00" * (_JPEG_TAIL_WINDOW - 2) + b"\xff\xd9") == JPEG
    )
    assert parse_sd_thumbnail(_reply(JPEG + b"\x07\xff\xd9\x00"))[2] == JPEG


def test_an_embedded_end_marker_is_not_the_cut_point():
    # An embedded preview ends with its own marker long before the picture's.
    inner = b"\xff\xd8" + b"\x44" * 30 + b"\xff\xd9"
    picture = b"\xff\xd8\xff\xe1" + inner + b"\x55" * 60 + b"\xff\xd9"
    assert _trim_jpeg_tail(picture) == picture
    assert _trim_jpeg_tail(picture + b"\x00\x01\x02\x03") == picture


def test_an_end_marker_far_from_the_end_leaves_the_bytes_alone():
    # Only an embedded marker, further back than the window: not cut there.
    truncated = b"\xff\xd8" + b"\x44" * 10 + b"\xff\xd9" + b"\x55" * 60
    assert _trim_jpeg_tail(truncated) == truncated
    beyond = JPEG + b"\x00" * (_JPEG_TAIL_WINDOW + 1)
    assert _trim_jpeg_tail(beyond) == beyond


def test_a_picture_with_no_end_marker_is_returned_unchanged():
    assert _trim_jpeg_tail(b"\xff\xd8" + b"\x11" * 40) == b"\xff\xd8" + b"\x11" * 40
    assert _trim_jpeg_tail(b"\xff\xd8") == b"\xff\xd8"
    assert _trim_jpeg_tail(b"\xff\xd8\xd9") == b"\xff\xd8\xd9"
    # The shortest picture there is, and nothing shorter comes back.
    assert _trim_jpeg_tail(b"\xff\xd8\xff\xd9") == b"\xff\xd8\xff\xd9"
    assert _trim_jpeg_tail(b"\xff\xd8\xff\xd9\x00\x00") == b"\xff\xd8\xff\xd9"


def test_an_empty_or_non_jpeg_picture_is_returned_unchanged():
    assert _trim_jpeg_tail(b"") == b""
    assert parse_sd_thumbnail(_reply(b"")) == (7, _record_epoch_s(REC), b"")
    assert _trim_jpeg_tail(b"\xff") == b"\xff"
    other = b"\x89PNG" + b"\x00" * 8 + b"\xff\xd9\x00\x00"
    assert _trim_jpeg_tail(other) == other
    assert _trim_jpeg_tail(b"\xff\xd9\x00\x00") == b"\xff\xd9\x00\x00"


def test_the_delete_request_layout():
    req = sd_delete_request([REC, REC2], event_type=2)
    assert len(req) == 14 + 10 * 2
    assert struct.unpack_from("<IIBBBBh", req, 0) == (0, 2, 0, 1, 2, 0, 2)
    # Each record: STimeDay (year, month, day, Java weekday, h, m, s) + index.
    y, mo, d, wd, h, mi, s = struct.unpack_from("<HBBBBBB", req, 14)
    assert (y, mo, d, h, mi, s) == (2026, 11, 9, 14, 5, 7)
    assert wd == 2  # a Monday: Calendar.DAY_OF_WEEK, Sunday = 1
    assert struct.unpack_from("<h", req, 22)[0] == 0
    assert struct.unpack_from("<h", req, 32)[0] == 1


class _Session:
    def __init__(self, thumbs=None, delete_reply=None):
        self.sent = []
        self._thumbs = thumbs or {}
        self._delete_reply = delete_reply

    async def async_avio_request_all(self, cmd, payload, *, response_cmd, **kw):
        self.sent.append((cmd, payload))
        assert response_cmd == IOTYPE_USER_IPCAM_SD_THUMBNAIL_RESP
        ch = struct.unpack_from("<I", payload, 0)[0]
        n = (len(payload) - 4) // 8
        out = []
        for i in range(n):
            when = struct.unpack_from("<q", payload, 4 + 8 * i)[0]
            if when in self._thumbs:
                out.append(
                    SimpleNamespace(
                        payload=struct.pack("<Iq", ch, when) + self._thumbs[when]
                    )
                )
        return out

    async def async_avio_request(self, cmd, payload, *, response_cmd, timeout):
        self.sent.append((cmd, payload))
        assert response_cmd == IOTYPE_USER_IPCAM_DELLISTEVENT_RESP
        return (
            None
            if self._delete_reply is None
            else SimpleNamespace(payload=self._delete_reply)
        )


def test_thumbnails_come_back_keyed_by_record(make_camera_device_client):
    cam = make_camera_device_client("A000088")
    sess = _Session(thumbs={_record_epoch_s(REC): b"\xff\xd8one"})
    out = asyncio.run(cam.async_get_sd_thumbnails([REC, REC2], session=sess))
    assert out == {REC: b"\xff\xd8one"}  # REC2 had no picture
    assert sess.sent[0][0] == IOTYPE_USER_IPCAM_SD_THUMBNAIL_REQ


def test_thumbnails_come_back_ending_at_the_end_marker(make_camera_device_client):
    cam = make_camera_device_client("A000088")
    sess = _Session(thumbs={_record_epoch_s(REC): JPEG + b"\x00\x01\x02\x03"})
    out = asyncio.run(cam.async_get_sd_thumbnails([REC], session=sess))
    assert out == {REC: JPEG}


def _many(n):
    """``n`` recordings a minute apart."""
    return [
        SdEvent(2026, 11, 9, 14, i, 7, channel=0, event=2, status=0) for i in range(n)
    ]


def _starts(payload):
    n = (len(payload) - 4) // 8
    return list(struct.unpack_from(f"<{n}q", payload, 4))


@pytest.mark.parametrize(
    "n, sizes", [(1, [1]), (20, [20]), (21, [20, 1]), (45, [20, 20, 5])]
)
def test_no_request_names_more_than_the_camera_takes(
    make_camera_device_client, n, sizes
):
    cam = make_camera_device_client("A001064")
    records = _many(n)
    starts = [_record_epoch_s(r) for r in records]
    sess = _Session(thumbs={s: b"\xff\xd8%d" % s for s in starts})
    out = asyncio.run(cam.async_get_sd_thumbnails(records, session=sess))
    assert out == {r: b"\xff\xd8%d" % s for r, s in zip(records, starts, strict=True)}
    assert [len(_starts(p)) for _, p in sess.sent] == sizes
    assert [s for _, p in sess.sent for s in _starts(p)] == starts
    # each request under a number of its own
    channels = [struct.unpack_from("<I", p, 0)[0] for _, p in sess.sent]
    assert len(set(channels)) == len(channels)


def test_a_request_without_any_reply_is_the_last(make_camera_device_client):
    """Asked for a screenful, a camera that has stopped answering would hold
    the caller for a full wait per request."""
    cam = make_camera_device_client("A001064")
    records = _many(60)
    first = {_record_epoch_s(r): b"\xff\xd8x" for r in records[:20]}
    sess = _Session(thumbs=first)
    out = asyncio.run(cam.async_get_sd_thumbnails(records, session=sess))
    assert list(out) == records[:20]
    assert len(sess.sent) == 2


def test_what_came_before_a_failure_is_kept(make_camera_device_client):
    cam = make_camera_device_client("A001064")
    records = _many(40)
    sess = _Session(thumbs={_record_epoch_s(r): b"\xff\xd8x" for r in records})
    ask = sess.async_avio_request_all

    async def _fails_second(*a, **kw):
        if sess.sent:
            raise ConnectionError("closed")
        return await ask(*a, **kw)

    sess.async_avio_request_all = _fails_second
    out = asyncio.run(cam.async_get_sd_thumbnails(records, session=sess))
    assert list(out) == records[:20]


def test_thumbnails_need_a_live_session(make_camera_device_client):
    cam = make_camera_device_client("A000088")
    cam._stream_session = None
    assert asyncio.run(cam.async_get_sd_thumbnails([REC])) == {}


class _Card(_Session):
    """A camera that answers every delete the same, as the real ones do, and
    lists what is on its card: ``events`` and ``continuous`` by start time."""

    def __init__(self, events=(), continuous=(), deletes=True, page=None):
        super().__init__(delete_reply=bytes(16))
        self.held = {0: set(events), 0x12: set(continuous)}
        self.deletes = deletes
        self.page = page
        self.listed = []

    async def async_avio_request(self, cmd, payload, *, response_cmd, timeout):
        if self.deletes:
            # The count the camera goes by is one byte.
            for i in range(payload[10]):
                when = struct.unpack_from("<H6B", payload, 14 + 10 * i)
                start = _epoch((*when[:3], *when[4:]))
                for held in self.held.values():
                    held.discard(start)
        return await super().async_avio_request(
            cmd, payload, response_cmd=response_cmd, timeout=timeout
        )

    async def async_avio_request_all(self, cmd, payload, *, response_cmd, done, **kw):
        assert response_cmd == IOTYPE_USER_IPCAM_LISTEVENT_RESP
        lo, hi = _epoch(_stimeday(payload, 4)), _epoch(_stimeday(payload, 12))
        self.listed.append((lo, hi, payload[20]))
        if self.page is not None:
            replies = self.page(lo, hi)
        else:
            here = sorted(t for t in self.held[payload[20]] if lo <= t <= hi)
            replies = [_list_page([stimeday(t) + bytes(4) for t in here])]
        out = [SimpleNamespace(payload=p) for p in replies]
        done(out)
        return out


def _epoch(ymdhms):
    return int(datetime(*ymdhms, tzinfo=UTC).timestamp())


def _list_page(records, *, end_flag=1, total=1, count=None):
    count = len(records) if count is None else count
    return struct.pack("<IIBBBB", 0, total, 0, end_flag, count, 0) + b"".join(records)


def _delete(make_camera_device_client, records, session):
    cam = make_camera_device_client("A000088")
    return asyncio.run(cam.async_delete_sd_recordings(records, session=session))


T1, T2 = _record_epoch_s(REC), _record_epoch_s(REC2)


def test_a_delete_is_true_once_the_recording_is_gone_from_the_list(
    make_camera_device_client,
):
    card = _Card(events=[T1, T2])
    assert _delete(make_camera_device_client, [REC], card) is True
    assert card.held[0] == {T2}
    for lo, hi, _selector in card.listed:
        assert lo <= T1 <= hi
        assert timedelta(days=1) <= timedelta(seconds=hi - lo) <= timedelta(days=3)


def test_a_recording_still_listed_was_not_deleted(make_camera_device_client):
    """The camera's answer is the same either way."""
    card = _Card(events=[T1, T2], deletes=False)
    assert _delete(make_camera_device_client, [REC], card) is False
    assert _delete(make_camera_device_client, [REC, REC2], card) is False


def test_a_recording_is_looked_for_in_both_lists(make_camera_device_client):
    """One that is not marked continuous, but is, must not pass for gone."""
    assert REC.continuous is False
    card = _Card(continuous=[T1], deletes=False)
    assert _delete(make_camera_device_client, [REC], card) is False
    assert _delete(make_camera_device_client, [REC], _Card(continuous=[T1])) is True


def test_a_delete_that_cannot_be_confirmed_is_not_a_success(
    make_camera_device_client,
):
    # Inside the window asked for, so that is not what is wrong with these.
    other = stimeday(T1 - 3600) + bytes(4)
    for name, replies in {
        "no answer": [],
        "no end": [_list_page([other], end_flag=0, total=2)],
        "a slot never filled in": [_list_page([other, bytes(12)])],
        "fewer records than declared": [_list_page([other], count=2)],
        "not a list": [b"\x00"],
    }.items():
        card = _Card(events=[T1], page=lambda lo, hi, replies=replies: replies)
        assert _delete(make_camera_device_client, [REC], card) is None, name
    # And one whose list half fails.
    calls = []

    def only_the_first(lo, hi):
        calls.append(lo)
        return [_list_page([])] if len(calls) == 1 else []

    card = _Card(events=[T1], page=only_the_first)
    assert _delete(make_camera_device_client, [REC], card) is None
    assert len(calls) == 2


def test_recordings_days_apart_are_each_looked_for(make_camera_device_client):
    old = REC._replace(day=1)
    card = _Card(events=[T1, _record_epoch_s(old)], deletes=False)
    card.held[0].discard(T1)
    assert _delete(make_camera_device_client, [REC, old], card) is False
    assert all(hi - lo <= 3 * 86400 for lo, hi, _selector in card.listed)


def test_a_delete_of_more_than_one_byte_can_count_is_split(make_camera_device_client):
    start = datetime(2026, 11, 9, tzinfo=UTC)
    records = []
    for m in range(300):
        t = start + timedelta(minutes=m)
        records.append(SdEvent(*t.timetuple()[:6], channel=0, event=0, status=0))
    card = _Card(continuous=[_record_epoch_s(r) for r in records])
    assert _delete(make_camera_device_client, records, card) is True
    assert [struct.unpack_from("<I", p, 4)[0] for _c, p in card.sent] == [
        _SD_DELETE_MAX,
        300 - _SD_DELETE_MAX,
    ]


def test_delete_reports_done_refused_or_silence(make_camera_device_client):
    cam = make_camera_device_client("A000088")
    assert (
        asyncio.run(cam.async_delete_sd_recordings([REC], session=_Card(events=[T1])))
        is True
    )
    assert (
        asyncio.run(
            cam.async_delete_sd_recordings(
                [REC], session=_Session(delete_reply=b"\x01")
            )
        )
        is False
    )
    assert (
        asyncio.run(cam.async_delete_sd_recordings([REC], session=_Session())) is None
    )
    cam._stream_session = None
    assert asyncio.run(cam.async_delete_sd_recordings([REC])) is None


def test_a_single_delete_carries_the_records_event_type(make_camera_device_client):
    cam = make_camera_device_client("A000088")
    sess = _Session(delete_reply=b"\x00")
    asyncio.run(cam.async_delete_sd_recordings([REC], session=sess))
    cmd, payload = sess.sent[0]
    assert cmd == IOTYPE_USER_IPCAM_DELLISTEVENT_REQ
    assert struct.unpack_from("<IIBBBBh", payload, 0)[6] == REC.event
